"""Real journal acceptance scenarios; no model, live daemon or filesystem edits."""
from dataclasses import asdict
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import re
import sqlite3
import uuid

import pytest

from src.cooperation.admin import cleanup
from src.cooperation.identity import CooperationIdentity
from src.cooperation import quota
from src.cooperation.models import (PROTOCOL, ApplyResponse, Participant, ReadResponse, RegisterSuccess, parse_apply,
                                    parse_read, parse_register)
from src.cooperation.service import (HEARTBEAT_DEADLINE_SECONDS, LEASE_RENEW_MIN_SECONDS, LEASE_RENEW_SECONDS,
                                     LEASE_TTL_SECONDS, RECONNECT_WINDOW_SECONDS, REGISTER_GUIDANCE,
                                     STALE_REVISION_RETRY, CooperationService, _published_next_free)
from src.cooperation.store import CooperationError, Store, canonical

#: The default and largest checkpoint interval: a holder that makes no further
#: call stays live this long after its acquire.
WINDOW = 300.0
#: Minutes of a peer's heartbeats that outlast a silent holder's window.
PAST_WINDOW_MINUTES = int(WINDOW // 60) + 1
#: How long a racing process waits for the other one to start, and then for a
#: locked journal: when it connects, in each of the store's three tries to open
#: the transaction and when it commits. The product waits one second each time,
#: and after the third try answers ``busy``. On a loaded Windows runner the
#: journal stayed locked for longer, so the loser answered without learning who
#: had won. Repeating a call that answered ``busy`` is no substitute: a store
#: that no longer opened its writes with ``BEGIN IMMEDIATE`` answers ``busy`` at
#: once, and the second call would hide that.
RACER_WAIT_SECONDS = 20
#: How long a race waits for each answer: longer than all those waits together,
#: so a journal that stays locked is reported as ``busy``. Every wait ends with
#: what it waits for, so only a race that hangs takes this long.
RACE_ANSWER_SECONDS = 150


def resource(key="file.py", kind="physical_file", access="write"):
    return {"resource_type": kind, "resource_key": key, "access": access}


class Harness:
    def __init__(self, tmp_path):
        self.now = 1000.0
        self.checkout = tmp_path / "checkout"
        self.checkout.mkdir()
        self.directory = tmp_path / "state"
        self.identity = CooperationIdentity("repository_test", "workspace_test", "checkout_test", str(self.checkout), "a" * 40, "dev")
        self.service = CooperationService(self.directory, clock=lambda: self.now,
                                          priority_verifier=lambda participant, priority: priority["source"] == "authorized_user")
        self.service.start()

    def register(self, task, *, identity=None, scope=None, parent=None, **extra):
        args = {"protocol": PROTOCOL, "checkout_path": str(self.checkout), "task_id": task, "attempt_id": "1", "root_task_id": task,
                "scope": scope or [resource(".", "physical_subtree"), resource("dev", "integration_target", "integrate"), resource("api", "logical_intent"), resource("pytest", "heavy_execution")]}
        if parent:
            args.update(parent_id=parent["participant_id"], parent_capability=parent["capability"], root_task_id=parent["task"], contract_revision="a" * 64)
        args.update(extra)
        result = self.service.register(parse_register(args), identity or self.identity)
        assert result["status"] == "ok", result
        return {**result, "task": task, "identity": identity or self.identity, "contract_revision": args.get("contract_revision"), "parent_id": args.get("parent_id")}

    def read(self, **extra):
        response = self.service.read(parse_read({"protocol": PROTOCOL, "repository_id": self.identity.repository_id, **extra}), self.identity)
        ReadResponse.model_validate(response)
        return response

    def request(self, actor, action, **extra):
        args = {"protocol": PROTOCOL, "repository_id": self.identity.repository_id, "participant_id": actor["participant_id"], "capability": actor["capability"],
                "operation_id": str(uuid.uuid4()), "expected_revision": self.read()["revision"], "expected_generation": actor["generation"], "action": action}
        args.update(extra)
        return parse_apply(args)

    def apply(self, actor, action, **extra):
        result = self.service.apply(self.request(actor, action, **extra), actor["identity"])
        ApplyResponse.model_validate(result)
        if result["status"] == "ok" and not extra.get("subject_id"):
            actor["generation"] = result["generation"]
        return result

    def acquire(self, actor, *resources, **extra):
        return self.apply(actor, {"kind": "acquire", "resources": list(resources) or [resource()], "work_unit_id": "unit", "checkpoint": {"trigger": "unit done"}, **extra})

    def checkpoint(self, actor, *, name="cp", **extra):
        return self.apply(actor, {"kind": "checkpoint", "checkpoint_id": name, "release_ready": True, **extra})

    def proposal(self, actors, *, name="agreement", owner=None, pattern="single_writer_reviewers", resources=None, **terms):
        owner = owner or actors[0]
        return {"kind": "propose", "agreement_id": name, "pattern": pattern,
                "required_participants": [a["participant_id"] for a in actors],
                "task_bindings": [{"participant_id": a["participant_id"], "task_id": a["task"], "attempt_id": "1", "generation": a["generation"], "contract_revision": a["contract_revision"], "parent_id": a["parent_id"]} for a in actors],
                "terms": {"scope": "bounded file change", "resources": resources or [{**resource(), "owner": owner["participant_id"]}], "integrator": owner["participant_id"],
                          "checkpoint": {"trigger": "unit done"}, "completion_conditions": ["accepted checks and release"], **terms}}

    def ack(self, actor, agreement, **extra):
        action = {"kind": "acknowledge", "agreement_id": agreement["agreement_id"], "proposal_revision": agreement["proposal_revision"], "terms_digest": agreement["terms_digest"], **extra}
        return self.apply(actor, action)

    def recover(self, actor, *, subject=None, **extra):
        owner = subject or actor
        claims = [c for c in self.read()["claims"] if c["participant_id"] == owner["participant_id"]]
        action = {"kind": "recover", "service_epoch": self.service.epoch, "previous_generation": owner["generation"],
                  "execution_evidence": {"kind": "stopped", "reference": "host exit receipt", "execution_id": "execution-1"},
                  "reconciliation": {"checkpoint_id": None, "inspected": True, "summary": "dirty state inspected"},
                  "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims], **extra}
        return self.apply(actor, action, **({"subject_id": subject["participant_id"], "expected_generation": subject["generation"]} if subject else {}))


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.service.close()


def test_atomic_set_and_idempotent_receipts_c02_c04_c05(h):
    a, b = h.register("a"), h.register("b")
    request = h.request(a, {"kind": "acquire", "resources": [resource()], "work_unit_id": "one", "checkpoint": {"trigger": "done"}})
    first = h.service.apply(request, h.identity)
    assert first["status"] == "ok"
    assert h.acquire(b, resource("free.py"), resource())["error"] == "claim_conflict"
    assert len(h.read()["claims"]) == 1
    assert h.service.apply(request, h.identity) == first
    changed = request.model_dump()
    changed["action"]["work_unit_id"] = "changed"
    assert h.service.apply(parse_apply(changed), h.identity)["error"] == "idempotency_conflict"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1


def _racing_apply(directory, identity, request, barrier, output):
    service = CooperationService(directory, clock=lambda: 1000.0)
    # These are separate DB clients of one authority, not separate lifecycle owners.
    service.started, service.epoch = True, 1
    service.store.timeout = RACER_WAIT_SECONDS
    barrier.wait(timeout=RACER_WAIT_SECONDS)
    output.put(service.apply(parse_apply(request), CooperationIdentity(**identity)))


def _race(h, requests):
    """What each request was answered when a process of its own sent it at the same moment."""
    ctx = multiprocessing.get_context("spawn")
    barrier, output = ctx.Barrier(len(requests)), ctx.Queue()
    processes = [ctx.Process(target=_racing_apply, args=(str(h.directory), asdict(h.identity), request, barrier, output)) for request in requests]
    for process in processes:
        process.start()
    results = [output.get(timeout=RACE_ANSWER_SECONDS) for _ in processes]
    for process in processes:
        process.join(timeout=RACE_ANSWER_SECONDS)
        assert process.exitcode == 0
    return sorted(result.get("error", result["status"]) for result in results)


def test_multiprocess_same_resource_exactly_one_winner_c01(h):
    a, b = h.register("a"), h.register("b")
    action = {"kind": "acquire", "resources": [resource()], "work_unit_id": "unit", "checkpoint": {"trigger": "done"}}
    requests = [h.request(actor, action).model_dump() for actor in (a, b)]
    assert _race(h, requests) == ["claim_conflict", "ok"]
    assert len(h.read()["claims"]) == 1


def test_counterproposal_generation_and_deadline_c03_c18_c27(h):
    a, b = h.register("a"), h.register("b")
    proposed = h.apply(a, h.proposal([a, b]))["agreement"]
    assert h.ack(a, proposed)["agreement"]["state"] == "proposed"
    counter = h.proposal([a, b], owner=b)
    counter.update(proposal_revision=2, supersedes=1)
    req = h.request(b, counter)
    updated = h.service.apply(req, h.identity)
    assert updated["status"] == "ok"
    assert h.ack(a, proposed)["error"] == "stale_revision"
    assert h.ack(a, updated["agreement"])["agreement"]["state"] == "proposed"
    assert h.ack(b, updated["agreement"])["agreement"]["state"] == "committed"
    assert h.acquire(a)["error"] == "claim_conflict"
    assert h.acquire(b, agreement_id="agreement")["status"] == "ok"
    c, d = h.register("c"), h.register("d")
    pending = h.apply(c, h.proposal([c, d], name="expired", resources=[{**resource("other.py"), "owner": c["participant_id"]}], acknowledgement_timeout_seconds=10))["agreement"]
    h.now += 11
    assert h.ack(d, pending)["error"] == "proposal_expired"


def test_stale_restart_recovery_keeps_quarantine_c06_c07_c27(h):
    a = h.register("a")
    assert h.acquire(a)["status"] == "ok"
    h.now += WINDOW + 1
    b = h.register("b")
    assert h.read()["claims"][0]["quarantined"]
    assert h.acquire(b)["error"] == "claim_conflict"
    assert h.apply(a, {"kind": "heartbeat"})["error"] == "stale_generation"
    before = h.service.epoch
    h.service.close()
    h.service.start()
    assert h.service.epoch == before + 1
    assert h.recover(a)["status"] == "ok"
    assert h.apply(a, {"kind": "heartbeat"}, expected_generation=1)["error"] == "stale_generation"
    # The restart suspected nobody: the peer that was live acquires on the
    # generation it had, with no recovery of its own (#901).
    assert h.acquire(b)["status"] == "ok"
    assert b["generation"] == 1


# A coordinator start used to suspect every participant and quarantine every
# claim, so each restart of the daemon cost every live session a recover. Now a
# start suspects nobody: a participant that was active keeps its state while it
# calls again before its reconnection deadline, and only one that stays silent
# past it is suspected, with the reason a start used to give everyone (#901).


def _restart(h, *, down=0.0):
    """Stop the coordinator, keep it down for ``down`` seconds and start it; returns the reconnection deadline."""
    h.service.close()
    h.now += down
    h.service.start()
    return h.now + RECONNECT_WINDOW_SECONDS


def _state(h, actor):
    participant = _participant(h, actor)
    return participant["status"], participant.get("reason"), participant["service_epoch"]


def _committed_agreement(h, proposer, peer, *, owner):
    proposed = h.apply(proposer, h.proposal([proposer, peer], owner=owner,
                                            resources=[{**resource("agreed.py"), "owner": owner["participant_id"]}]))["agreement"]
    assert h.ack(proposer, proposed)["status"] == "ok"
    committed = h.ack(peer, proposed)["agreement"]
    assert committed["state"] == "committed"
    return committed


def test_a_start_advances_the_epoch_once_and_leaves_the_journal_as_it_was(h):
    holder, peer = h.register("holder"), h.register("peer")
    assert h.acquire(holder)["status"] == "ok"
    _committed_agreement(h, holder, peer, owner=peer)
    before = h.read()
    for _ in range(2):
        epoch = h.service.epoch
        _restart(h)
        assert h.service.epoch == epoch + 1
    after = h.read(cursor=before["snapshot_cursor"])
    assert after["service_epoch"] == before["service_epoch"] + 2
    # Nobody is suspected, no claim quarantined, no agreement suspended, and
    # the starts wrote no event and moved no revision.
    assert (after["revision"], after["events"]) == (before["revision"], [])
    for records in ("participants", "claims", "agreements"):
        assert after[records] == before[records], records


def test_a_participant_that_calls_inside_the_reconnection_window_keeps_its_state_and_claims(h):
    holder = h.register("holder")
    assert h.acquire(holder)["status"] == "ok"
    held = h.read()["claims"]
    # Prepared before the restart: a start moves no revision, so it is still current.
    heartbeat = h.request(holder, {"kind": "heartbeat"})
    # An hour of downtime is the coordinator's silence, not the holder's: both
    # its 120 seconds and its unit's window ran out while nobody could call.
    deadline = _restart(h, down=3600)
    h.now = deadline
    answered = h.service.apply(heartbeat, h.identity)
    assert (answered["status"], answered["generation"], answered["service_epoch"]) == ("ok", 1, h.service.epoch)
    # Confirmed in the new epoch on the generation it had, with the same claims.
    confirmed = _participant(h, holder)
    assert (confirmed["status"], confirmed["generation"], confirmed["running"]) == ("active", 1, True)
    assert (confirmed["service_epoch"], confirmed["last_seen"]) == (h.service.epoch, deadline)
    assert h.read()["claims"] == held
    assert not held[0]["quarantined"]
    # Its unit goes on as if the coordinator had never stopped.
    assert h.checkpoint(holder)["status"] == "ok"
    assert _release(h, holder)["status"] == "ok"


def test_a_participant_that_misses_the_reconnection_window_is_suspected_as_a_start_used_to(h):
    holder, peer = h.register("holder"), h.register("peer")
    assert h.acquire(holder)["status"] == "ok"
    _committed_agreement(h, holder, peer, owner=peer)
    deadline = _restart(h, down=3600)
    # The peer reconnects in the window's last second; the holder never calls.
    h.now = deadline
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    inside = h.read()
    assert {p["status"] for p in inside["participants"]} == {"active"}
    assert not inside["claims"][0]["quarantined"]
    h.now = deadline + 1
    after = h.read(cursor=inside["snapshot_cursor"])
    assert _state(h, holder) == ("suspect", "coordinator_restart", h.service.epoch - 1)
    assert _state(h, peer) == ("active", None, h.service.epoch)
    # One reconcile event, for the participant that did not reconnect.
    assert [(event["kind"], event["subject_id"], event["payload"]["reason"]) for event in after["events"]] == [
        ("reconcile", holder["participant_id"], "coordinator_restart")]
    assert after["revision"] == inside["revision"] + 1
    assert after["claims"][0]["quarantined"]
    assert [(a["state"], a["reason"]) for a in after["agreements"]] == [("suspended", "coordinator_restart")]
    # From here on it is the path a restart always took: refused with the
    # reason and the epoch to recover in, then recovered into a new generation.
    refused = h.apply(holder, {"kind": "heartbeat"})
    assert _suspected(refused, holder, "coordinator_restart"), refused
    assert refused["service_epoch"] == h.service.epoch
    assert h.recover(holder)["status"] == "ok"
    assert (holder["generation"], _state(h, holder)) == (2, ("active", None, h.service.epoch))
    assert h.read()["claims"] == []


def test_a_start_never_cuts_the_window_of_a_work_unit(h):
    holder = h.register("holder")
    due = h.acquire(holder)["claims"][0]["checkpoint_due"]
    assert _restart(h) < due
    # Silent past the reconnection deadline, but inside the window its acquire advertised (#628).
    h.now = due
    assert _state(h, holder) == ("active", None, h.service.epoch - 1)
    h.now = due + 1
    assert _state(h, holder) == ("suspect", "coordinator_restart", h.service.epoch - 1)


def test_each_start_opens_a_new_reconnection_window(h):
    """A coordinator that could not be reached after one start costs nobody its window at the next."""
    holder, idle = h.register("holder"), h.register("idle")
    assert h.acquire(holder)["status"] == "ok"
    held = h.read()["claims"]
    # A start, five seconds of service in which nobody calls, ten minutes
    # away, and a second start: the first start's deadline is long past.
    first = _restart(h)
    h.now += 5
    second = _restart(h, down=600)
    assert second > first + RECONNECT_WINDOW_SECONDS
    h.now = second
    for actor in (holder, idle):
        assert h.apply(actor, {"kind": "heartbeat"})["status"] == "ok"
        assert (actor["generation"], _state(h, actor)) == (1, ("active", None, h.service.epoch))
    assert h.read()["claims"] == held


def test_a_silent_holder_stays_live_until_the_window_of_the_last_start_closes(h):
    """The documented price of a window at every start: starts closer than the window keep a silent holder live."""
    allowance = _allowance(UNKNOWN_REVIEWER)
    silent, peer = h.register("silent", scope=[allowance]), h.register("peer", scope=[allowance])
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    assert h.acquire(silent, allowance, checkpoint=short)["status"] == "ok"
    first = _restart(h, down=3600)
    # The peer answers every start; the holder answers none.
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    for _ in range(5):
        h.now += 100
        last = _restart(h)
        assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
        assert h.acquire(peer, allowance)["error"] == "claim_conflict"
    assert h.now > first + 3 * RECONNECT_WINDOW_SECONDS
    assert _state(h, silent) == ("active", None, h.service.epoch - 6)
    h.now = last
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    assert _state(h, silent) == ("active", None, h.service.epoch - 6)
    # Once the starts stop, the last window closes and the allowance is free.
    h.now = last + 1
    assert _state(h, silent) == ("suspect", "coordinator_restart", h.service.epoch - 6)
    assert h.acquire(peer, allowance)["status"] == "ok"


def test_a_start_gives_no_window_to_a_participant_that_was_already_suspect(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    lapsed = h.register("lapsed", scope=[allowance])
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    due = h.acquire(lapsed, allowance, checkpoint=short)["claims"][0]["checkpoint_due"]
    h.now += RECONNECT_WINDOW_SECONDS + 1
    # This registration's reconciliation suspects the silent holder.
    other = h.register("other", scope=[allowance])
    before = h.read()
    assert _state(h, lapsed) == ("suspect", "heartbeat_overdue", h.service.epoch)
    _restart(h)
    after = h.read(cursor=before["snapshot_cursor"])
    # It keeps its reason and its epoch, and the start wrote nothing about it.
    assert _state(h, lapsed) == ("suspect", "heartbeat_overdue", h.service.epoch - 1)
    assert (after["revision"], after["events"]) == (before["revision"], [])
    with h.service.store.transaction(write=False) as db:
        windows = dict(db.execute("SELECT participant_id, checkpoint_due FROM participant_windows").fetchall())
    assert windows == {lapsed["participant_id"]: due, other["participant_id"]: h.now + RECONNECT_WINDOW_SECONDS}
    # So its quarantined allowance stays free for the next session, as before the start.
    assert h.acquire(other, allowance)["status"] == "ok"


def test_an_idle_participant_that_calls_inside_the_reconnection_window_needs_no_recover(h):
    idle, _ = _idle_after_a_unit(h)
    deadline = _restart(h, down=3600)
    h.now = deadline
    # Accepted on the generation it had: a restart inside the window is no lapse to revive.
    assert h.acquire(idle, resource("next.py"))["status"] == "ok"
    assert (idle["generation"], _state(h, idle)) == (1, ("active", None, h.service.epoch))


def test_an_idle_lapse_from_before_a_start_keeps_its_reason_and_still_needs_recover(h):
    idle, due = _idle_after_a_unit(h)
    _suspected_by_a_peer_read(h, idle, due)
    _restart(h)
    # Only a lapse of the current epoch is revived by the participant's own
    # call (#620); this one is refused with the reason it was suspected for.
    refused = h.acquire(idle, resource("next.py"))
    assert _suspected(refused, idle, "heartbeat_overdue"), refused
    assert _recover_from_checkpoint(h, idle)["status"] == "ok"
    assert h.acquire(idle, resource("next.py"))["status"] == "ok"


def test_a_party_inside_its_reconnection_window_counts_as_live_for_its_peers(h):
    proposer, peer = h.register("proposer"), h.register("peer")
    proposed = h.apply(proposer, h.proposal([proposer, peer], owner=peer))["agreement"]
    assert h.ack(proposer, proposed)["status"] == "ok"
    _restart(h, down=600)
    # The proposer has not called since the start. Its consent stands, the
    # final acknowledgement commits instead of suspending, and the owner
    # executes under the agreement, which needs every party live.
    committed = h.ack(peer, proposed)["agreement"]
    assert (committed["state"], committed.get("reason")) == ("committed", None)
    assert h.acquire(peer, agreement_id="agreement")["status"] == "ok"
    assert _state(h, proposer) == ("active", None, h.service.epoch - 1)


def test_a_recover_inside_the_reconnection_window_suspends_the_agreements_a_start_used_to(h):
    writer, reviewer = h.register("writer"), h.register("reviewer")
    agreement = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    assert h.ack(writer, agreement)["status"] == "ok"
    assert h.ack(reviewer, agreement)["agreement"]["state"] == "committed"
    _restart(h, down=600)
    assert h.apply(reviewer, {"kind": "heartbeat"})["status"] == "ok"
    # The writer stops and recovers before any call has confirmed it. A start
    # used to suspend its agreement first; the recover now does, so the new
    # generation cannot complete the consent the stopped execution gave.
    assert h.recover(writer)["status"] == "ok"
    assert (writer["generation"], _state(h, writer)) == (2, ("active", None, h.service.epoch))
    assert [(a["state"], a.get("reason")) for a in h.read()["agreements"]] == [("suspended", "coordinator_restart")]
    passed = [{"name": "checks", "status": "passed"}]
    for party in (writer, reviewer):
        refused = h.checkpoint(party, agreement_id="agreement", checks=passed)
        assert refused["error"] == "scope_denied", refused
    assert [a["state"] for a in h.read()["agreements"]] == ["suspended"]
    # As after any suspension, a revision with fresh bindings and fresh
    # acknowledgements commits again, on the writer's new generation.
    revised = h.apply(writer, {**h.proposal([writer, reviewer]), "supersedes": 1, "proposal_revision": 2})
    assert revised["status"] == "ok", revised
    assert h.ack(writer, revised["agreement"])["status"] == "ok"
    recommitted = h.ack(reviewer, revised["agreement"])["agreement"]
    assert recommitted["state"] == "committed", recommitted
    assert {b["participant_id"]: b["generation"] for b in recommitted["task_bindings"]}[writer["participant_id"]] == 2


def _pending_handoff(h, handed=None, parties=None):
    """A committed handoff whose old owner holds the claim and has recorded the checkpoint the new owner accepted."""
    handed = handed or resource()
    scope = [resource(".", "physical_subtree"), handed]
    old, new = parties or (h.register("old", scope=scope), h.register("new", scope=scope))
    claims = h.acquire(old, handed)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff",
                                       resources=[{**handed, "owner": new["participant_id"]}]))["agreement"]
    assert h.ack(old, proposal)["status"] == "ok"
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    action = {"kind": "handoff", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims],
              "old_owner": old["participant_id"], "new_owner": new["participant_id"],
              "old_generation": old["generation"], "new_generation": new["generation"],
              "checkpoint_id": "cp", "agreement_id": "agreement"}
    return old, new, action


def test_a_handoff_waits_for_a_new_owner_that_has_not_called_since_the_start(h):
    """Inside its window a participant keeps what it holds; it is not handed a claim before it has called."""
    old, new, action = _pending_handoff(h)
    _restart(h, down=7200)
    refused = h.apply(old, action)
    assert (refused["error"], refused["participant_id"]) == ("stale_generation", new["participant_id"]), refused
    assert (refused["generation"], refused["service_epoch"]) == (1, h.service.epoch)
    assert "has not been confirmed since the coordinator restarted" in refused["message"]
    assert [c["participant_id"] for c in h.read()["claims"]] == [old["participant_id"]]
    # One call of the new owner's own, and the same handoff goes through.
    assert h.apply(new, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(old, action)["status"] == "ok"
    assert [c["participant_id"] for c in h.read()["claims"]] == [new["participant_id"]]


def test_a_new_owner_that_never_reconnects_leaves_the_claim_with_the_old_owner(h):
    """The session that was to receive the claim ended while the coordinator was away."""
    old, new, action = _pending_handoff(h)
    deadline = _restart(h, down=7200)
    assert h.apply(old, action)["error"] == "stale_generation"
    h.now = deadline
    assert h.apply(old, action)["error"] == "stale_generation"
    assert h.apply(old, {"kind": "heartbeat"})["status"] == "ok"
    h.now = deadline + 1
    assert _state(h, new) == ("suspect", "coordinator_restart", h.service.epoch - 1)
    # The claim is still the old owner's, unquarantined, to release or keep.
    (claim,) = h.read()["claims"]
    assert (claim["participant_id"], claim["quarantined"]) == (old["participant_id"], False)
    assert _release(h, old)["status"] == "ok"


def test_a_relayed_call_inside_the_reconnection_window_confirms_the_parent_and_the_child(h):
    parent = h.register("parent")
    child = _relayed_child(h, parent)
    deadline = _restart(h, down=3600)
    assert h.apply(parent, {"kind": "heartbeat"}, **_relay(child))["status"] == "ok"
    for actor in (parent, child):
        assert _state(h, actor) == ("active", None, h.service.epoch)
    # Confirmed, their later silence is an ordinary lapse, not a missed reconnection.
    h.now = deadline + 1
    for actor in (parent, child):
        assert _state(h, actor) == ("suspect", "heartbeat_overdue", h.service.epoch)


def test_parent_authority_scope_and_relay_c11_c12_c13(h):
    parent, peer = h.register("parent"), h.register("peer")
    child = h.register("child", parent=parent, scope=[resource()])
    assert h.acquire(child, resource("else.py"))["error"] == "scope_denied"
    assert h.apply(peer, {"kind": "heartbeat"}, subject_id=child["participant_id"])["error"] == "unauthorized_actor"
    assert h.apply(peer, {"kind": "heartbeat"}, participant_id=parent["participant_id"])["error"] == "unauthorized_actor"
    proposal = h.apply(parent, h.proposal([parent, child]))["agreement"]
    h.ack(parent, proposal)
    ack = {"kind": "acknowledge", "agreement_id": "agreement", "proposal_revision": 1, "terms_digest": proposal["terms_digest"], "acceptance_mode": "parent_relay"}
    result = h.apply(parent, ack, subject_id=child["participant_id"])
    assert result["agreement"]["state"] == "committed"
    assert result["event"]["actor_id"] == parent["participant_id"]
    assert result["event"]["subject_id"] == child["participant_id"]
    assert h.recover(peer, subject=child)["error"] == "unauthorized_actor"
    assert h.recover(parent, subject=child)["status"] == "ok"
    serialized = canonical(h.read())
    for participant in (parent, peer, child):
        assert participant["capability"] not in serialized


def _intent(resources=(), dependencies=(), priority="normal"):
    return {"kind": "declare_intent", "resources": list(resources), "dependencies": list(dependencies),
            "priority": {"value": priority, "source": "authorized_user", "evidence_ref": "host verified instruction"}, "checkpoint": {"trigger": "done"}}


def _dependency(producer, consumer, artifact="result"):
    return {"producer_task": producer["task"], "consumer_task": consumer["task"], "artifact_id": artifact}


def test_duplicate_intent_dependencies_are_rejected_without_mutation(h):
    producer, consumer = h.register("producer"), h.register("consumer")
    assert h.apply(consumer, _intent([resource("old.py")], [_dependency(producer, consumer, "old")]))["status"] == "ok"
    before = h.read()
    dependency = _dependency(producer, consumer, "new")
    request = h.request(consumer, _intent([resource("new.py")], [dependency, dependency]))
    result = h.service.apply(request, h.identity)
    assert result["error"] == "invalid_request"
    assert h.read() == before
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM receipts WHERE operation_id=?", (request.operation_id,)).fetchone()[0] == 0
    corrected = request.model_dump()
    corrected["action"]["dependencies"].pop()
    assert h.service.apply(parse_apply(corrected), h.identity)["status"] == "ok"


def _artifact(h, producer, artifact="result", head="b" * 40):
    return {"artifact_id": artifact, "producer_task_id": producer["task"], "producer_attempt_id": "1", "repository_id": h.identity.repository_id,
            "base_revision": "a" * 40, "head_revision": head, "path": "file.py", "digest": "c" * 64,
            "media_type": "text/plain", "summary": "implementation", "checks": [{"name": "focused", "status": "passed"}]}


def _accept(artifact, consumer):
    return {"kind": "accept_artifact", **{key: artifact[key] for key in ("artifact_id", "digest", "head_revision", "producer_task_id", "producer_attempt_id")},
            "consumer_task_id": consumer["task"], "consumer_attempt_id": "1", "checks": [{"name": "hash and revision verified", "status": "passed"}]}


def test_cycles_dependency_inheritance_and_artifact_gate_c14_c15_c20(h):
    producer, consumer, ordinary = [h.register(name) for name in ("producer", "consumer", "ordinary")]
    assert h.apply(producer, _intent([resource()]))["status"] == "ok"
    assert h.apply(ordinary, _intent([resource()]))["status"] == "ok"
    assert h.apply(consumer, _intent([resource("consumer.py")], [_dependency(producer, consumer)], "urgent"))["status"] == "ok"
    queue = h.read()["ready"]
    assert queue[0]["participant_id"] == producer["participant_id"] and queue[0]["effective_priority"] == 2
    assert h.acquire(consumer, resource("consumer.py"))["error"] == "dependency_wait"
    cyclic = h.apply(producer, _intent([resource()], [_dependency(consumer, producer, "other")]))
    assert cyclic["error"] == "dependency_cycle" and cyclic["cycle"][0] == cyclic["cycle"][-1]
    assert h.acquire(ordinary)["error"] == "priority_wait"
    artifact = _artifact(h, producer)
    assert h.checkpoint(producer, artifacts=[artifact])["status"] == "ok"
    bad = _accept(artifact, consumer)
    bad["head_revision"] = "changed"
    assert h.apply(consumer, bad)["error"] == "artifact_mismatch"
    assert h.apply(consumer, _accept(artifact, consumer))["status"] == "ok"
    assert h.acquire(consumer, resource("consumer.py"))["status"] == "ok"
    queue = h.read()["ready"]
    assert next(t for t in queue if t["participant_id"] == producer["participant_id"])["effective_priority"] == 1
    updated = _artifact(h, producer, head="d" * 40)
    h.checkpoint(producer, name="cp2", artifacts=[updated])
    assert next(p for p in h.read()["participants"] if p["participant_id"] == consumer["participant_id"])["status"] == "suspect"


def test_aging_nonpreemption_and_heavy_gate_c16_c17_c30(h):
    a, b = h.register("a"), h.register("b")
    h.apply(a, _intent([resource()], priority="background"))
    # Keep the participants alive without extending or preempting claims.
    for _ in range(6):
        h.now += 100
        h.apply(a, {"kind": "heartbeat"})
        h.apply(b, {"kind": "heartbeat"})
    h.apply(b, _intent([resource()]))
    queue = h.read()["ready"]
    assert queue[0]["participant_id"] == a["participant_id"]
    assert h.acquire(a)["status"] == "ok"
    h.apply(b, _intent([resource()], priority="urgent"))
    assert h.acquire(b)["error"] == "claim_conflict"
    for _ in range(4):
        h.now += 100
        heartbeat = h.apply(a, {"kind": "heartbeat"})
        h.apply(b, {"kind": "heartbeat"})
    assert heartbeat["checkpoint_required"]
    heavy = h.register("heavy")
    assert h.acquire(heavy, resource("pytest", "heavy_execution"))["error"] == "execution_lease_required"


def test_handoff_exact_checkpoint_atomic_transfer_c19(h):
    old, new = h.register("old"), h.register("new")
    claims = h.acquire(old)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff"))["agreement"]
    h.ack(old, proposal)
    assert h.ack(new, proposal, accepted_checkpoint="cp")["error"] == "scope_denied"
    action = {"kind": "handoff", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims],
              "old_owner": old["participant_id"], "new_owner": new["participant_id"], "old_generation": 1, "new_generation": 1,
              "checkpoint_id": "cp", "agreement_id": "agreement"}
    assert h.apply(old, action)["error"] == "scope_denied"
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    assert h.checkpoint(old)["error"] == "stale_revision"
    transferred = h.apply(old, action)
    assert transferred["status"] == "ok", transferred
    assert [c["participant_id"] for c in h.read()["claims"]] == [new["participant_id"]]


@pytest.mark.parametrize("recovered_party", ["recipient", "observer"])
def test_handoff_requires_fresh_generation_bound_consent_after_recovery(h, recovered_party):
    old, new, observer = h.register("old"), h.register("new"), h.register("observer")
    parties = [old, new, observer]
    claims = h.acquire(old)["claims"]
    proposal = h.apply(old, h.proposal(parties, owner=new, pattern="handoff"))["agreement"]
    assert h.ack(old, proposal)["status"] == "ok"
    assert h.ack(observer, proposal)["status"] == "ok"
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    assert h.recover(new if recovered_party == "recipient" else observer)["status"] == "ok"
    action = {"kind": "handoff", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims],
              "old_owner": old["participant_id"], "new_owner": new["participant_id"],
              "old_generation": old["generation"], "new_generation": new["generation"],
              "checkpoint_id": "cp", "agreement_id": "agreement"}
    request = h.request(old, action)
    before = h.read()
    denied = h.service.apply(request, h.identity)
    assert denied["status"] == "error", denied
    assert denied["error"] == "stale_generation", denied
    assert h.read() == before
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT 1 FROM receipts WHERE operation_id=?", (request.operation_id,)).fetchone() is None

    # Fresh terms and acknowledgements, including checkpoint acceptance, restore
    # admission without borrowing any consent from the previous generation.
    assert h.apply(old, {"kind": "cancel", "agreement_id": "agreement", "reason": "rebind recovered execution"})["status"] == "ok"
    fresh = h.apply(old, h.proposal(parties, name="fresh", owner=new, pattern="handoff"))["agreement"]
    action["agreement_id"] = "fresh"
    assert h.ack(old, fresh)["status"] == "ok"
    assert h.ack(observer, fresh)["status"] == "ok"
    assert h.apply(old, action)["error"] == "scope_denied"
    assert h.ack(new, fresh, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    accepted_request = h.request(old, action)
    transferred = h.service.apply(accepted_request, h.identity)
    assert transferred["status"] == "ok", transferred
    assert [c["participant_id"] for c in h.read()["claims"]] == [new["participant_id"]]
    assert h.recover(new)["status"] == "ok"
    assert h.service.apply(accepted_request, h.identity) == transferred
    assert h.read()["claims"] == []  # Receipt replay never transfers ownership again.


def test_disablement_retention_and_unfenced_shell_c21_c22_c23_c24_c26(h):
    a, b = h.register("duplicate-a"), h.register("duplicate-b")
    h.apply(a, {"kind": "heartbeat"})
    h.apply(b, {"kind": "heartbeat"})
    h.apply(a, {"kind": "cancel", "reason": "own task complete"})
    assert next(p for p in h.read()["participants"] if p["participant_id"] == b["participant_id"])["status"] == "active"
    h.now += 31 * 86400
    assert h.service.collect_terminal() == 1
    assert h.read(cursor=0)["error"] == "cursor_expired"
    assert h.read()["minimum_cursor"] > 0
    h.recover(b)
    h.acquire(b)
    # Cooperating metadata does not intercept arbitrary writes, intentionally.
    (h.checkout / "file.py").write_text("nonparticipant write")
    assert h.read()["claims"]
    h.service.enabled = False
    assert h.apply(b, {"kind": "heartbeat"})["error"] == "store_unavailable"
    assert h.read()["claims"]
    other = CooperationService(h.directory)
    with pytest.raises(CooperationError, match="running"):
        other.start()


def test_offline_owner_cleanup_c07a_c11a_c11b(h):
    a = h.register("a")
    claims = h.acquire(a)["claims"]
    args = dict(repository_id=h.identity.repository_id, participant_id=a["participant_id"], expected_generation=1,
                claims=[{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims], execution_pid=999999,
                checkpoint_id=None, inspection="inspected dirty checkout", reason="lost capability", owner_authorized=True,
                stopped_probe=lambda pid: True)
    with pytest.raises(CooperationError, match="running"):
        cleanup(h.directory, **args)
    h.service.close()
    with pytest.raises(CooperationError):
        cleanup(h.directory, **{**args, "owner_authorized": False})
    with pytest.raises(CooperationError):
        cleanup(h.directory, **{**args, "stopped_probe": lambda pid: False})
    with pytest.raises(CooperationError):
        cleanup(h.directory, **{**args, "claims": []})
    assert cleanup(h.directory, **args)["released"] == [claims[0]["claim_id"]]
    h.service.start()
    assert not h.read()["claims"]
    # Cleanup clears the verifier, so even the original capability reads as an ended registration (#797).
    assert _void(h.apply(a, {"kind": "heartbeat"}), "ENDED_REGISTRATION")
    assert not list(h.checkout.iterdir())


def _crash_transaction(path, identity, request, after_commit):
    service = CooperationService(path, clock=lambda: 1000.0)
    service.started, service.epoch = True, 1
    original = service.store.transaction
    @contextmanager
    def crash_boundary(*args, **kwargs):
        with original(*args, **kwargs) as db:
            yield db
            if not after_commit:
                os._exit(37)
        os._exit(37)
    service.store.transaction = crash_boundary
    service.apply(parse_apply(request), CooperationIdentity(**identity))


@pytest.mark.parametrize("after_commit", [False, True])
def test_process_crash_transaction_boundary_c07(h, after_commit):
    actor = h.register("crash")
    request = h.request(actor, {"kind": "acquire", "resources": [resource()], "work_unit_id": "crash-unit", "checkpoint": {"trigger": "done"}})
    ctx = multiprocessing.get_context("spawn")
    process = ctx.Process(target=_crash_transaction, args=(str(h.directory), asdict(h.identity), request.model_dump(), after_commit))
    process.start()
    process.join(timeout=15)
    assert process.exitcode == 37
    with h.service.store.transaction(write=False) as db:
        for table in ("claims", "events", "receipts"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == int(after_commit)
    h.service.close()
    h.service.start()
    if after_commit:
        # The committed claim survives the restart unquarantined while its
        # holder may still reconnect (#901).
        assert not h.read()["claims"][0]["quarantined"]
        # Original committed receipt remains recoverable after a restart.
        assert h.service.apply(request, h.identity)["status"] == "ok"
        # A replayed receipt is no call of the holder's: it neither refreshes
        # nor confirms it, so a holder that stays silent past its unit's window
        # is quarantined as one that missed its reconnection.
        h.now += WINDOW + 1
        assert h.read()["claims"][0]["quarantined"]
        assert _state(h, actor) == ("suspect", "coordinator_restart", h.service.epoch - 1)


def test_busy_and_unknown_schema_preserve_data(h):
    a = h.register("a")
    with h.service.store.transaction() as db:
        result = h.service.apply(parse_apply({"protocol": PROTOCOL, "repository_id": h.identity.repository_id, "participant_id": a["participant_id"], "capability": a["capability"],
                                             "operation_id": "busy", "expected_revision": 1, "expected_generation": 1, "action": {"kind": "heartbeat"}}), h.identity)
        assert result["error"] == "busy"
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("PRAGMA user_version=99")
    with pytest.raises(CooperationError, match="Unsupported"):
        h.service.start()
    with sqlite3.connect(h.service.store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM participants").fetchone()[0] == 1


def test_concurrent_counterproposals_c03(h):
    a, b = h.register("a"), h.register("b")
    proposal = h.apply(a, h.proposal([a, b]))["agreement"]
    h.ack(a, proposal)
    counter = h.proposal([a, b], owner=b)
    counter.update(proposal_revision=2, supersedes=1)
    requests = [h.request(actor, counter).model_dump() for actor in (a, b)]
    assert _race(h, requests) == ["ok", "stale_revision"]
    assert h.read()["agreements"][0]["state"] == "proposed"
    assert h.ack(b, proposal)["error"] == "stale_revision"


def test_private_checkout_edits_and_shared_integration_c08(h, tmp_path):
    other_path = tmp_path / "other"
    other_path.mkdir()
    identity = CooperationIdentity(h.identity.repository_id, "other-workspace", "checkout_other", str(other_path), "a" * 40, "feature")
    a, b = h.register("a"), h.register("b", identity=identity)
    assert h.acquire(a, resource(), resource("api", "logical_intent"))["status"] == "ok"
    assert h.acquire(b, resource(), resource("api", "logical_intent"))["status"] == "ok"
    for actor in (a, b):
        h.checkpoint(actor)
        held = [c for c in h.read()["claims"] if c["participant_id"] == actor["participant_id"]]
        assert h.apply(actor, {"kind": "release", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in held], "reason": "done"})["status"] == "ok"
    assert h.acquire(a, resource("dev", "integration_target", "integrate"))["status"] == "ok"
    assert h.acquire(b, resource("dev", "integration_target", "integrate"))["error"] == "claim_conflict"


def test_checkpoint_cannot_release_a_later_unit(h):
    actor = h.register("a")
    first = h.acquire(actor)["claims"]
    h.checkpoint(actor)
    release = lambda claims: {"kind": "release", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims], "reason": "done"}
    assert h.apply(actor, release(first))["status"] == "ok"
    second = h.acquire(actor)["claims"]
    assert h.apply(actor, release(second))["error"] == "scope_denied"
    h.checkpoint(actor, name="new-unit")
    assert h.apply(actor, release(second))["status"] == "ok"


def test_cancelled_or_wrong_producer_does_not_open_gate(h):
    producer, consumer, stranger = [h.register(name) for name in ("producer", "consumer", "stranger")]
    h.apply(consumer, _intent([resource("consume.py")], [_dependency(producer, consumer)]))
    artifact = _artifact(h, stranger)
    h.checkpoint(stranger, artifacts=[artifact])
    assert h.apply(consumer, _accept(artifact, consumer))["status"] == "ok"
    assert h.acquire(consumer, resource("consume.py"))["error"] == "dependency_wait"
    h.apply(producer, {"kind": "cancel", "reason": "user stopped this producer"})
    assert h.acquire(consumer, resource("consume.py"))["error"] == "dependency_wait"


def test_idle_and_blocked_time_do_not_age(h):
    producer, idle, blocked = [h.register(name) for name in ("producer", "idle", "blocked")]
    h.apply(blocked, _intent([resource()], [_dependency(producer, blocked)], "background"))
    for _ in range(12):
        h.now += 100
        for actor in (producer, idle, blocked):
            h.apply(actor, {"kind": "heartbeat"})
    h.apply(idle, _intent([resource()], priority="background"))
    artifact = _artifact(h, producer)
    h.checkpoint(producer, artifacts=[artifact])
    h.apply(blocked, _accept(artifact, blocked))
    queued = {t["participant_id"]: t for t in h.read()["ready"]}
    assert queued[idle["participant_id"]]["effective_priority"] == 0
    assert queued[blocked["participant_id"]]["effective_priority"] == 0


def test_reconciliation_invalidates_paginated_snapshot_and_emits_events(h):
    h.register("a")
    h.register("b")
    first = h.read(limit=1)
    h.now += 121
    second = h.read(limit=1, offset=1)
    assert second["revision"] > first["revision"]
    assert second["snapshot_cursor"] > first["snapshot_cursor"]
    events = h.read(cursor=first["snapshot_cursor"])["events"]
    assert len(events) == 2
    assert all(e["kind"] == "reconcile" and e["payload"]["reason"] == "heartbeat_overdue" for e in events)
    assert h.read()["revision"] == second["revision"]


def test_snapshot_time_pins_aging_across_queue_pages(h):
    for task in ("a", "b"):
        actor = h.register(task)
        h.apply(actor, {"kind": "declare_intent", "resources": [resource(task)], "checkpoint": {"trigger": "done"}})
    # Set an eligible-wait boundary without waiting long enough for liveness expiry.
    with h.service.store.transaction() as db:
        from src.cooperation.store import bodies
        for participant in bodies(db, "participants", h.identity.repository_id):
            participant["eligible_wait_seconds"] = 599
            h.service._save_participant(db, participant)
    full = h.read(limit=100)
    first = h.read(limit=1)
    h.now += 2
    second = h.read(limit=1, offset=1, snapshot_time=first["snapshot_time"])
    assert first["revision"] == second["revision"]
    assert first["snapshot_time"] == second["snapshot_time"]
    assert first["ready"] + second["ready"] == full["ready"]
    assert h.read()["ready"][0]["effective_priority"] > first["ready"][0]["effective_priority"]
    assert h.read(snapshot_time=h.now + 1)["error"] == "invalid_request"


def test_proposal_expiry_and_a_missed_reconnection_advance_snapshot_revision(h):
    a, b = h.register("a"), h.register("b")
    proposal = h.proposal([a, b])
    proposal["terms"]["acknowledgement_timeout_seconds"] = 1
    assert h.apply(a, proposal)["status"] == "ok"
    before = h.read()
    h.now += 2
    expired = h.read(cursor=before["snapshot_cursor"])
    assert expired["revision"] > before["revision"]
    assert expired["events"][0]["payload"]["reason"] == "proposal_expired"
    h.service.close()
    h.service.start()
    # A start writes nothing to the journal; the epoch says that it happened.
    restarted = h.read(cursor=expired["snapshot_cursor"])
    assert (restarted["revision"], restarted["events"]) == (expired["revision"], [])
    assert restarted["service_epoch"] == expired["service_epoch"] + 1
    # Neither party calls inside the reconnection window.
    h.now += RECONNECT_WINDOW_SECONDS + 1
    missed = h.read(cursor=expired["snapshot_cursor"])
    assert missed["revision"] == expired["revision"] + 2
    assert [e["payload"]["reason"] for e in missed["events"]] == ["coordinator_restart"] * 2


def test_task_attempt_composites_and_snapshot_pagination(h):
    h.register("a:b", attempt_id="c")
    h.register("a", attempt_id="b:c")
    for index in range(4):
        h.register("task" + str(index))
    first = h.read(limit=2)
    second = h.read(limit=2, offset=first["next_snapshot_offset"])
    assert first["snapshot_counts"]["participants"] == 6
    assert first["snapshot_truncated"] and second["snapshot_offset"] == 2
    assert not {p["participant_id"] for p in first["participants"]} & {p["participant_id"] for p in second["participants"]}
    assert len(h.read()["ready"]) == 6


def test_owner_cleanup_oversize_audit_rolls_back(h):
    actor = h.register("a")
    claim = h.acquire(actor)["claims"][0]
    h.service.close()
    with pytest.raises(CooperationError, match="bounds"):
        cleanup(h.directory, repository_id=h.identity.repository_id, participant_id=actor["participant_id"], expected_generation=1,
                claims=[{"claim_id": claim["claim_id"], "expected_revision": claim["revision"]}], execution_pid=123,
                checkpoint_id=None, inspection="x" * 4001, reason="test", owner_authorized=True, stopped_probe=lambda pid: True)
    h.service.start()
    assert len(h.read()["claims"]) == 1


def test_accepted_edges_cannot_reopen_a_cycle(h):
    a, b = h.register("a"), h.register("b")
    h.apply(b, _intent([resource("b.py")], [_dependency(a, b, "x")]))
    artifact = _artifact(h, a, "x")
    h.checkpoint(a, artifacts=[artifact])
    h.apply(b, _accept(artifact, b))
    assert h.apply(a, _intent([resource()], [_dependency(b, a, "y")]))["error"] == "dependency_cycle"
    h.checkpoint(a, name="changed", artifacts=[_artifact(h, a, "x", head="d" * 40)])
    assert h.read()["status"] == "ok"
    assert h.acquire(b, resource("b.py"))["error"] == "dependency_wait"


def test_committed_gate_cannot_be_removed_by_intent(h):
    a, b = h.register("a"), h.register("b")
    proposal = h.apply(a, h.proposal([a, b], owner=b, pattern="producer_consumer", resources=[{**resource("b.py"), "owner": b["participant_id"]}], dependencies=[_dependency(a, b)]))["agreement"]
    h.ack(a, proposal)
    assert h.ack(b, proposal)["agreement"]["state"] == "committed"
    assert h.acquire(b, resource("b.py"), agreement_id="agreement")["error"] == "dependency_wait"
    assert h.apply(b, _intent([resource("b.py")]))["status"] == "ok"
    assert h.acquire(b, resource("b.py"), agreement_id="agreement")["error"] == "dependency_wait"


def test_large_ready_response_is_bounded_before_commit(h):
    actors = [h.register("task" + str(index)) for index in range(101)]
    result = h.apply(actors[0], _intent([resource()]))
    assert result["status"] == "ok"
    assert len(result["ready"]) == 100 and result["ready_count"] == 101 and result["ready_truncated"]


def test_reconciliation_freezes_cycle_component_only(h):
    a, b, independent = [h.register(name) for name in ("a", "b", "independent")]
    # Simulate corruption or an imported older journal, not an allowed API path.
    with h.service.store.transaction() as db:
        for index, dependency in enumerate((_dependency(a, b), _dependency(b, a, "other"))):
            dependency.update(producer_attempt_id="1", consumer_attempt_id="1", gate="consumer_accepted")
            db.execute("INSERT INTO dependencies VALUES (?,?,NULL,?)", ("corrupt" + str(index), h.identity.repository_id, canonical(dependency)))
    snapshot = h.read()
    assert snapshot["dependency_cycles"] == [["a/1", "b/1", "a/1"]]
    assert {p["task_id"] for p in snapshot["participants"] if p["status"] == "suspect"} == {"a", "b"}
    assert h.acquire(independent, resource("independent.py"))["status"] == "ok"


def test_final_reviewer_checkpoint_completes_released_agreement(h):
    writer, reviewer, next_writer = [h.register(name) for name in ("writer", "reviewer", "next")]
    agreement = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    h.ack(writer, agreement)
    h.ack(reviewer, agreement)
    claims = h.acquire(writer, agreement_id="agreement")["claims"]
    h.checkpoint(writer, agreement_id="agreement", checks=[{"name": "writer checks", "status": "passed"}])
    h.apply(writer, {"kind": "release", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims], "reason": "done"})
    assert h.read()["agreements"][0]["state"] == "checkpointed"
    h.checkpoint(reviewer, agreement_id="agreement", checks=[{"name": "review", "status": "passed"}])
    assert h.read()["agreements"][0]["state"] == "completed"
    assert h.acquire(next_writer)["status"] == "ok"


def test_unrelated_artifact_acceptance_preserves_eligible_age(h):
    producer, consumer = h.register("producer"), h.register("consumer")
    h.apply(consumer, _intent([resource()], priority="background"))
    artifact = _artifact(h, producer)
    h.checkpoint(producer, artifacts=[artifact])
    for _ in range(6):
        h.now += 100
        h.apply(consumer, {"kind": "heartbeat"})
        h.apply(producer, {"kind": "heartbeat"})
    h.apply(consumer, _accept(artifact, consumer))
    task = next(t for t in h.read()["ready"] if t["participant_id"] == consumer["participant_id"])
    assert task["effective_priority"] == 1 and task["eligible_wait_seconds"] == 600


def test_unblocked_task_joins_after_already_ready_task(h):
    producer, blocked, ready = [h.register(name) for name in ("producer", "blocked", "ready")]
    h.apply(blocked, _intent([resource()], [_dependency(producer, blocked)]))
    h.apply(ready, _intent([resource()]))
    artifact = _artifact(h, producer)
    h.checkpoint(producer, artifacts=[artifact])
    h.apply(blocked, _accept(artifact, blocked))
    queue = [task["participant_id"] for task in h.read()["ready"] if task["resources"]]
    assert queue == [ready["participant_id"], blocked["participant_id"]]
    assert h.acquire(ready)["status"] == "ok"


def _inject_dependencies(h, edges):
    with h.service.store.transaction() as db:
        for producer, consumer in edges:
            dependency = {**_dependency(producer, consumer), "producer_attempt_id": "1",
                          "consumer_attempt_id": "1", "gate": "consumer_accepted"}
            db.execute("INSERT INTO dependencies VALUES (?,?,NULL,?)",
                       (str(uuid.uuid4()), h.identity.repository_id, canonical(dependency)))


def test_intersecting_cycles_quarantine_entire_component_and_held_claim(h):
    a, b, c, independent = [h.register(name) for name in ("a", "b", "c", "independent")]
    assert h.acquire(c, resource("c.py"))["status"] == "ok"
    _inject_dependencies(h, [(a, b), (b, a), (a, c), (c, b)])
    snapshot = h.read()
    assert {p["task_id"] for p in snapshot["participants"] if p["status"] == "suspect"} == {"a", "b", "c"}
    assert snapshot["claims"][0]["quarantined"] is True
    assert snapshot["dependency_cycles_count"] == 1
    assert h.acquire(independent, resource("independent.py"))["status"] == "ok"


def test_long_cycle_errors_and_reconciliation_have_bounded_diagnostics(h):
    actors = [h.register(f"task{index:03}") for index in range(51)]
    _inject_dependencies(h, zip(actors, actors[1:]))
    rejected = h.apply(actors[0], _intent([resource()], [_dependency(actors[-1], actors[0])]))
    assert rejected["error"] == "dependency_cycle"
    assert len(rejected["cycle"]) == 50 and rejected["cycle_truncated"] is True
    # The rejected mutation rolled back; simulate a legacy corrupted closing edge.
    assert h.read()["dependency_cycles_count"] == 0
    _inject_dependencies(h, [(actors[-1], actors[0])])
    snapshot = h.read(limit=100)
    assert len(snapshot["dependency_cycles"][0]) == 50
    assert snapshot["dependency_cycles_count"] == 1 and snapshot["dependency_cycles_truncated"]
    assert all(p["status"] == "suspect" for p in snapshot["participants"])


def test_many_cycle_diagnostics_report_total_and_truncation(h):
    actors = [h.register(f"task{index:03}") for index in range(101)]
    _inject_dependencies(h, [(actor, actor) for actor in actors])
    snapshot = h.read(limit=100)
    assert len(snapshot["dependency_cycles"]) == 100
    assert snapshot["dependency_cycles_count"] == 101 and snapshot["dependency_cycles_truncated"]
    assert all(p["status"] == "suspect" for p in snapshot["participants"])


def test_cancel_receipt_replays_without_reauthorizing_cancelled_actor(h):
    actor = h.register("cancelled")
    request = h.request(actor, {"kind": "cancel", "reason": "task ended"})
    result = h.service.apply(request, h.identity)
    assert result["status"] == "ok" and result["cancelled"]
    assert h.service.apply(request, h.identity) == result
    assert h.apply(actor, {"kind": "heartbeat"})["error"] == "unauthorized_actor"


@pytest.mark.parametrize("state", ["completed", "cancelled", "expired", "rejected", "superseded"])
def test_terminal_agreement_cannot_be_cancelled_again(h, state):
    a, b = h.register("a"), h.register("b")
    agreement = h.apply(a, h.proposal([a, b]))["agreement"]
    # Exercise every stored terminal state, including historical superseded rows.
    agreement.update(state=state, terminal_at=h.now, reason="original outcome")
    with h.service.store.transaction() as db:
        h.service._save_agreement(db, h.identity.repository_id, agreement)
    h.now += 1
    before = h.read()
    request = h.request(b, {"kind": "cancel", "agreement_id": agreement["agreement_id"], "reason": "new outcome"})
    assert h.service.apply(request, h.identity)["error"] == "stale_revision"
    assert h.read() == before
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM receipts WHERE operation_id=?", (request.operation_id,)).fetchone()[0] == 0


def test_agreement_cancel_receipt_replays_after_terminal_guard(h):
    a, b = h.register("a"), h.register("b")
    agreement = h.apply(a, h.proposal([a, b]))["agreement"]
    request = h.request(a, {"kind": "cancel", "agreement_id": agreement["agreement_id"], "reason": "task ended"})
    result = h.service.apply(request, h.identity)
    assert result["status"] == "ok" and result["agreement"]["state"] == "cancelled"
    h.now += 1
    assert h.service.apply(request, h.identity) == result
    assert h.apply(b, {"kind": "cancel", "agreement_id": agreement["agreement_id"], "reason": "later cancellation"})["error"] == "stale_revision"


def test_inert_registration_retention_never_releases_established_ownership(h):
    unused, failed, used, owner, parent = [h.register(name) for name in ("unused", "failed", "used", "owner", "parent")]
    child = h.register("child", parent=parent)
    assert h.apply(used, {"kind": "heartbeat"})["status"] == "ok"
    assert h.acquire(owner)["status"] == "ok"
    assert h.apply(failed, {"kind": "heartbeat"}, capability="wrong-capability")["error"] == "unauthorized_actor"
    h.now += 30 * 86400
    h.service.collect_terminal()
    assert all(p["status"] != "cancelled" for p in h.read()["participants"])
    h.now += 1
    h.service.collect_terminal()
    snapshot = h.read()
    states = {p["task_id"]: p for p in snapshot["participants"]}
    assert {name for name, p in states.items() if p["status"] == "cancelled"} == {"unused", "failed", "child"}
    assert snapshot["claims"][0]["participant_id"] == owner["participant_id"]
    assert snapshot["claims"][0]["quarantined"] is True
    assert states["unused"]["generation"] == unused["generation"] + 1
    assert h.apply(unused, {"kind": "heartbeat"})["error"] == "unauthorized_actor"
    revision = snapshot["revision"]
    h.service.collect_terminal()
    assert h.read()["revision"] == revision
    assert h.register("unused", attempt_id="2")["participant_id"] != unused["participant_id"]


def test_old_journal_migration_never_guesses_unused_registration(h):
    actor = h.register("unknown-history")
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("DROP TABLE participant_activity")
        db.execute("DROP TABLE mailbox_notifications")
        db.execute("DROP TABLE mailbox_requests")
        db.execute("DROP TABLE message_receipts")
        db.execute("DROP TABLE messages")
        db.execute("PRAGMA user_version=1")
    h.service.start()
    h.now += 31 * 86400
    h.service.collect_terminal()
    assert h.read()["participants"][0]["status"] == "suspect"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert db.execute("SELECT participant_id FROM participant_activity").fetchone()[0] == actor["participant_id"]


def _cancelled_owner_with_open_agreement(h):
    owner = h.register("cancelled-owner")
    resources = [{**r, "owner": owner["participant_id"]} for r in
                 (resource(), resource("api", "logical_intent"))]
    agreement = h.apply(owner, h.proposal([owner], resources=resources))["agreement"]
    assert h.ack(owner, agreement)["agreement"]["state"] == "committed"
    claims = h.acquire(owner, resource(), resource("api", "logical_intent"),
                       agreement_id="agreement")["claims"]
    assert h.checkpoint(owner, agreement_id="agreement",
                        checks=[{"name": "publication", "status": "failed"}])["status"] == "ok"
    assert h.apply(owner, {"kind": "release", "claims": [
        {"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims],
        "reason": "execution stopped"})["status"] == "ok"
    assert h.apply(owner, {"kind": "cancel", "reason": "task ended"})["cancelled"]
    assert h.read()["agreements"][0]["state"] == "checkpointed"
    return owner


def test_cancelled_owner_can_close_failed_agreement_without_reactivation(h):
    owner = _cancelled_owner_with_open_agreement(h)
    before = next(p for p in h.read()["participants"] if p["participant_id"] == owner["participant_id"])
    successor = h.register("successor")
    resources = [{**r, "owner": successor["participant_id"]} for r in
                 (resource(), resource("api", "logical_intent"))]
    fresh = h.apply(successor, h.proposal([successor], name="fresh", resources=resources))["agreement"]
    assert h.ack(successor, fresh)["error"] == "claim_conflict"

    request = h.request(owner, {"kind": "cancel", "agreement_id": "agreement", "reason": "close failed work"})
    result = h.service.apply(request, h.identity)
    assert result["status"] == "ok", result
    assert result["agreement"]["state"] == "cancelled"
    assert result["agreement"]["terminal_at"] == h.now
    after = next(p for p in h.read()["participants"] if p["participant_id"] == owner["participant_id"])
    for key in ("status", "generation", "running", "intent", "terminal_at", "checkpoint"):
        assert after[key] == before[key]
    assert after["checkpoint"]["checks"][0]["status"] == "failed"
    assert h.ack(successor, fresh)["agreement"]["state"] == "committed"
    assert h.acquire(successor, resource(), resource("api", "logical_intent"),
                     agreement_id="fresh")["status"] == "ok"
    revision = h.read()["revision"]
    assert h.service.apply(request, h.identity) == result
    assert h.read()["revision"] == revision
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "agreement",
                           "reason": "new cancellation"})["error"] == "stale_revision"


@pytest.mark.parametrize("invalid", ["generation", "revision", "capability"])
def test_terminal_agreement_cancel_keeps_authentication_and_cas(h, invalid):
    owner = _cancelled_owner_with_open_agreement(h)
    before = h.read()
    extra = {"generation": {"expected_generation": owner["generation"] + 1},
             "revision": {"expected_revision": before["revision"] - 1},
             "capability": {"capability": "0" * 64}}[invalid]
    result = h.apply(owner, {"kind": "cancel", "agreement_id": "agreement", "reason": "close"},
                     **extra)
    assert result["error"] == {"generation": "stale_generation", "revision": "stale_revision",
                               "capability": "unauthorized_actor"}[invalid]
    after = h.read()
    assert after["revision"] == before["revision"]
    assert after["agreements"] == before["agreements"]


@pytest.mark.parametrize("action", [
    {"kind": "heartbeat"},
    {"kind": "acquire", "resources": [resource()], "work_unit_id": "new", "checkpoint": {"trigger": "done"}},
    {"kind": "checkpoint", "checkpoint_id": "new", "release_ready": True},
    {"kind": "release", "claims": [{"claim_id": "foreign-claim", "expected_revision": 1}], "reason": "not owned"},
    {"kind": "cancel", "reason": "cancel task again"},
])
def test_terminal_agreement_cleanup_grants_no_execution_actions(h, action):
    owner = _cancelled_owner_with_open_agreement(h)
    assert h.apply(owner, action)["error"] == "unauthorized_actor"
    assert h.recover(owner)["error"] == "unauthorized_actor"


def _void(refused, message="UNKNOWN_REGISTRATION", code="unauthorized_actor"):
    """Whether a refusal names the caller's registration void (#797), with no field beyond its words."""
    from src.cooperation import service
    return refused == {"protocol": PROTOCOL, "status": "error", "error": code, "message": getattr(service, message)}


def test_a_registration_another_journal_holds_is_refused_as_void(h, tmp_path):
    """A coordinator whose journal was reset, or another coordinator, holds no earlier participant."""
    a = h.register("a")
    request = h.request(a, {"kind": "heartbeat"})
    reset = CooperationService(tmp_path / "reset-state", clock=lambda: h.now)
    reset.start()
    try:
        refused = reset.apply(request, h.identity)
        ApplyResponse.model_validate(refused)
        assert _void(refused), refused
        read = parse_read({"protocol": PROTOCOL, "repository_id": h.identity.repository_id})
        unread = reset.read(read, h.identity)
        ReadResponse.model_validate(unread)
        assert _void(unread, "UNREGISTERED_REPOSITORY", "workspace_invalid"), unread
        with reset.store.transaction(write=False) as db:
            assert [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("participants", "receipts", "events")] == [0, 0, 0]
        later = reset.register(parse_register({"protocol": PROTOCOL, "checkout_path": str(h.checkout), "task_id": "later",
                                               "attempt_id": "1", "root_task_id": "later", "scope": [resource()]}), h.identity)
        assert [p["participant_id"] for p in reset.read(read, h.identity)["participants"]] == [later["participant_id"]]
        assert _void(reset.apply(request, h.identity))
    finally:
        reset.close()
    assert h.service.apply(request, h.identity)["status"] == "ok"


def test_only_an_unknown_caller_is_named_void_and_a_wrong_capability_stays_bare(h):
    a = h.register("a")
    elsewhere = h.register("elsewhere", identity=CooperationIdentity(**{**asdict(h.identity), "repository_id": "repository_other"}))
    before = h.read()
    nobody = h.apply({**a, "participant_id": str(uuid.uuid4())}, {"kind": "heartbeat"})
    # A participant of another repository gets the words an ID nobody holds gets.
    foreign = h.apply({**elsewhere, "identity": h.identity}, {"kind": "heartbeat"})
    assert _void(nobody) and _void(foreign), (nobody, foreign)
    wrong = h.apply(a, {"kind": "heartbeat"}, capability="0" * 64)
    assert (wrong["error"], wrong["message"]) == ("unauthorized_actor", "unauthorized_actor")
    assert h.read()["revision"] == before["revision"]


def test_a_registration_whose_capability_was_cleared_is_named_ended(h):
    """Retirement of an unused registration clears its verifier and keeps the row (#797)."""
    unused = h.register("unused")
    h.now += 31 * 86400
    h.service.collect_terminal()
    before = h.read()
    assert [p["status"] for p in before["participants"]] == ["cancelled"]
    for capability in (unused["capability"], "0" * 64):
        assert _void(h.apply(unused, {"kind": "heartbeat"}, capability=capability), "ENDED_REGISTRATION")
    child = {"protocol": PROTOCOL, "checkout_path": str(h.checkout), "task_id": "child", "attempt_id": "1",
             "root_task_id": "unused", "scope": [resource()], "parent_id": unused["participant_id"],
             "parent_capability": unused["capability"], "contract_revision": "a" * 64}
    assert _void(h.service.register(parse_register(child), h.identity), "ENDED_REGISTRATION")
    assert h.read()["revision"] == before["revision"]
    # The message's remedy: the ended attempt stays bound, a fresh one registers.
    again = {"protocol": PROTOCOL, "checkout_path": str(h.checkout), "task_id": "unused", "root_task_id": "unused",
             "scope": [resource()]}
    assert h.service.register(parse_register({**again, "attempt_id": "1"}), h.identity)["error"] == "scope_denied"
    fresh = h.service.register(parse_register({**again, "attempt_id": "2"}), h.identity)
    assert fresh["status"] == "ok"
    # The parent sends the child's registration again under its fresh attempt; the ended one stays ended.
    registered = h.service.register(parse_register({**child, "parent_id": fresh["participant_id"],
                                                    "parent_capability": fresh["capability"]}), h.identity)
    assert registered["status"] == "ok"
    roster = {p["participant_id"]: p for p in h.read()["participants"]}
    assert roster[registered["participant_id"]]["parent_id"] == fresh["participant_id"]
    assert _void(h.apply(unused, {"kind": "heartbeat"}, capability=unused["capability"]), "ENDED_REGISTRATION")


def test_a_mailbox_call_and_a_child_registration_name_a_void_registration(h):
    from src.cooperation.models import parse_send
    a, b = h.register("a"), h.register("b")
    ghost = str(uuid.uuid4())
    sent = h.service.send(parse_send({"protocol": PROTOCOL, "repository_id": h.identity.repository_id, "participant_id": ghost,
                                      "capability": a["capability"], "operation_id": str(uuid.uuid4()),
                                      "recipient_id": b["participant_id"], "body": "hello"}), h.identity)
    assert _void(sent), sent
    child = h.service.register(parse_register({
        "protocol": PROTOCOL, "checkout_path": str(h.checkout), "task_id": "child", "attempt_id": "1", "root_task_id": "a",
        "scope": [resource()], "parent_id": ghost, "parent_capability": a["capability"], "contract_revision": "a" * 64}), h.identity)
    assert _void(child), child
    assert len(h.read()["participants"]) == 2


def test_terminal_agreement_cancel_preserves_other_execution_claims(h):
    owner = _cancelled_owner_with_open_agreement(h)
    other = h.register("other")
    agreement = h.apply(other, h.proposal([other], name="foreign",
        resources=[{**resource("foreign.py"), "owner": other["participant_id"]}]))["agreement"]
    h.ack(other, agreement)
    held = h.acquire(other, resource("foreign.py"), agreement_id="foreign")["claims"]
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "foreign",
                           "reason": "not my agreement"})["error"] == "unauthorized_actor"
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "agreement",
                           "reason": "close my agreement"})["status"] == "ok"
    assert h.read()["claims"] == held
    assert next(a for a in h.read()["agreements"] if a["agreement_id"] == "foreign")["state"] == "active"


@pytest.mark.parametrize("cancelled", ["parent", "child"])
def test_terminal_agreement_cancel_cannot_use_parent_relay(h, cancelled):
    parent = h.register("parent")
    child = h.register("child", parent=parent)
    agreement = h.apply(child, h.proposal([child]))["agreement"]
    h.ack(child, agreement)
    actor = parent if cancelled == "parent" else child
    assert h.apply(actor, {"kind": "cancel", "reason": "task ended"})["cancelled"]
    before = h.read()
    result = h.apply(parent, {"kind": "cancel", "agreement_id": "agreement", "reason": "relay"},
                     subject_id=child["participant_id"], expected_generation=child["generation"])
    assert result["error"] == "unauthorized_actor"
    assert h.read()["revision"] == before["revision"]
    assert h.read()["agreements"] == before["agreements"]


def test_terminal_agreement_cancel_rejects_revoked_capability(h):
    owner = _cancelled_owner_with_open_agreement(h)
    # Model revoked credentials in this test's private journal, never live state.
    with h.service.store.transaction() as db:
        db.execute("UPDATE participants SET verifier=? WHERE id=?", ("revoked", owner["participant_id"]))
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "agreement",
                           "reason": "close"})["error"] == "unauthorized_actor"


def test_terminal_agreement_cancel_survives_restart_and_disablement(h):
    owner = _cancelled_owner_with_open_agreement(h)
    h.service.close()
    h.service.start()
    h.service.enabled = False
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "agreement",
                           "reason": "close metadata only"})["status"] == "ok"
    assert h.apply(owner, {"kind": "heartbeat"})["error"] == "unauthorized_actor"


@pytest.mark.parametrize("inconsistent", ["running", "claim"])
def test_terminal_agreement_cancel_refuses_inconsistent_execution_state(h, inconsistent):
    owner = _cancelled_owner_with_open_agreement(h)
    # Simulate an imported inconsistent journal in this test's private state.
    with h.service.store.transaction() as db:
        if inconsistent == "running":
            participant = h.service._participant(db, h.identity.repository_id, owner["participant_id"])
            participant["running"] = True
            h.service._save_participant(db, participant)
    if inconsistent == "claim":
        other = h.register("claim-source")
        claim = h.acquire(other, resource("other.py"))["claims"][0]
        with h.service.store.transaction() as db:
            claim["participant_id"] = owner["participant_id"]
            db.execute("UPDATE claims SET body=? WHERE id=?", (canonical(claim), claim["claim_id"]))
    before = h.read()
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "agreement",
                           "reason": "close"})["error"] == "scope_denied"
    after = h.read()
    assert after["revision"] == before["revision"]
    assert after["claims"] == before["claims"]
    assert after["agreements"] == before["agreements"]


# A reviewer identity this source knows nothing about, used to prove that the
# allowance queue needs no entry for the reviewer it is protecting.
UNKNOWN_REVIEWER = "Nebula-Reviewer[bot]"


def _allowance(reviewer, account="IEZhu", host="github.com"):
    return quota.resource(quota.quota_key(host, account, reviewer))


def _release(h, actor, *, reason="round complete"):
    claims = [c for c in h.read()["claims"] if c["participant_id"] == actor["participant_id"]]
    return h.apply(actor, {"kind": "release", "reason": reason,
                           "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims]})


def test_unknown_reviewer_allowance_queues_sessions_on_a_published_default_backoff(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    first, second = h.register("pr-653", scope=[allowance]), h.register("pr-661", scope=[allowance])
    acquired = h.acquire(first, allowance)
    assert acquired["status"] == "ok"
    assert acquired["claims"][0]["resource"]["resource_key"] == "github.com/iezhu:nebula-reviewer"
    # Another pull request, another session, the same account-wide allowance,
    # named from a different platform surface: still one claimed resource.
    # A raw key from a client that never called the helper: the service is what
    # makes two spellings of one reviewer the same claimed allowance.
    refused = h.acquire(second, {"resource_type": "external_quota", "access": "write",
                                 "resource_key": "GitHub.com/IEZhu:Nebula-Reviewer[bot]"})
    assert refused["error"] == "claim_conflict"
    assert refused["owner"] == first["participant_id"]
    assert refused["resource_key"] == allowance["resource_key"]
    assert refused.get("next_free_at") is None
    pause = quota.observed_pause(UNKNOWN_REVIEWER, "Nebula: this account's review budget is spent.", observed_at=h.now)
    assert (pause.source, pause.wait_seconds) == ("default", quota.DEFAULT_BACKOFF_SECONDS)
    assert h.checkpoint(first, external_quota=[quota.pause_observation(allowance["resource_key"], pause)])["status"] == "ok"
    published = h.acquire(second, allowance)
    assert published["error"] == "claim_conflict"
    assert published["next_free_at"] == h.now + quota.DEFAULT_BACKOFF_SECONDS
    assert _release(h, first, reason="pause published")["status"] == "ok"
    assert h.acquire(second, allowance)["status"] == "ok"


def test_two_reviewers_on_one_pull_request_are_held_independently(h):
    known, unknown = _allowance("coderabbitai[bot]"), _allowance(UNKNOWN_REVIEWER)
    scope = [known, unknown]
    a, b, c = h.register("a", scope=scope), h.register("b", scope=scope), h.register("c", scope=scope)
    assert h.acquire(a, known)["status"] == "ok"
    assert h.acquire(b, unknown)["status"] == "ok"
    assert [claim["resource"]["resource_key"] for claim in h.read()["claims"]] == [
        known["resource_key"], unknown["resource_key"]]
    assert h.acquire(c, known)["error"] == "claim_conflict"
    assert h.acquire(c, unknown)["error"] == "claim_conflict"
    assert h.checkpoint(a, name="round-a")["status"] == "ok"
    assert _release(h, a)["status"] == "ok"
    assert h.acquire(c, known)["status"] == "ok"


def test_heartbeat_expiry_frees_an_allowance_without_freeing_a_file(h):
    allowance, file = _allowance(UNKNOWN_REVIEWER), resource("src/a.py")
    dead, live = h.register("dead", scope=[allowance, file]), h.register("live", scope=[allowance, file])
    assert h.acquire(dead, allowance, file)["status"] == "ok"
    for _ in range(PAST_WINDOW_MINUTES):
        h.now += 60
        assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    quarantined = {c["resource"]["resource_key"]: c["quarantined"] for c in h.read()["claims"]}
    assert quarantined == {allowance["resource_key"]: True, "checkout_test:src/a.py": True}
    # The dead session's edits are still in the checkout, so its file claim holds.
    assert h.acquire(live, file)["error"] == "claim_conflict"
    taken = h.acquire(live, allowance)
    assert taken["status"] == "ok", taken
    # A session that comes back has to acquire again, and now finds it held.
    assert h.recover(dead)["status"] == "ok"
    assert h.acquire(dead, allowance)["error"] == "claim_conflict"


def test_a_quarantined_holder_that_is_still_alive_keeps_its_allowance(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder, other = h.register("holder", scope=[allowance]), h.register("other", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    assert h.apply(holder, {"kind": "cancel", "reason": "stop this round"})["cancel_pending"] is True
    assert [c["quarantined"] for c in h.read()["claims"]] == [True]
    assert h.acquire(other, allowance)["error"] == "claim_conflict"


def test_an_automatic_review_nobody_requested_is_published_as_consumed_allowance(h):
    allowance = _allowance("coderabbitai[bot]")
    observer = h.register("observer", scope=[allowance])
    record = quota.consumed_observation(allowance["resource_key"],
                                        "CodeRabbit reviewed the push automatically; nobody requested it.",
                                        observed_at=h.now)
    assert h.checkpoint(observer, external_quota=[record])["status"] == "ok"
    participant = [p for p in h.read()["participants"] if p["participant_id"] == observer["participant_id"]][0]
    assert participant["checkpoint"]["external_quota"] == [record]
    assert not h.read()["claims"]


def test_an_allowance_registered_as_a_snapshot_read_is_refused(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    reading = {**allowance, "access": "snapshot_read"}
    # A snapshot read conflicts with nothing, so a scope that declares one for
    # an allowance would let its session acquire the key a writer is holding.
    refused = h.service.register(parse_register(
        {"protocol": PROTOCOL, "checkout_path": str(h.checkout), "task_id": "reader",
         "attempt_id": "1", "root_task_id": "reader", "scope": [reading]}), h.identity)
    assert refused["error"] == "scope_denied"
    holder = h.register("holder", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    reader = h.register("reader", scope=[allowance])
    assert h.acquire(reader, reading)["error"] == "scope_denied"
    assert h.acquire(reader, {**allowance, "access": "integrate"})["error"] == "scope_denied"
    assert [c["participant_id"] for c in h.read()["claims"]] == [holder["participant_id"]]


def test_a_published_pause_cannot_push_other_sessions_past_the_capped_wait(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder, other = h.register("holder", scope=[allowance]), h.register("other", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    capped = quota.pause_observation(allowance["resource_key"], quota.observed_pause(
        UNKNOWN_REVIEWER, "Nebula is out of budget, retry after 999999999 minutes", observed_at=h.now))
    assert capped["next_free_at"] == h.now + quota.MAX_WAIT_SECONDS
    assert h.checkpoint(holder, name="capped", external_quota=[capped])["status"] == "ok"
    assert h.acquire(other, allowance)["next_free_at"] == h.now + quota.MAX_WAIT_SECONDS
    # A record a client builds itself is refused at the boundary, so the time
    # the service hands to every other session stays inside the cap.
    with pytest.raises(ValueError, match="maximum"):
        h.checkpoint(holder, name="absurd",
                     external_quota=[{**capped, "next_free_at": h.now + quota.MAX_WAIT_SECONDS + 1}])


def _participant(h, actor):
    return [p for p in h.read()["participants"] if p["participant_id"] == actor["participant_id"]][0]


def test_a_published_pause_outlives_the_work_unit_that_published_it(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder, other = h.register("holder", scope=[allowance]), h.register("other", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    pause = quota.observed_pause(UNKNOWN_REVIEWER, "Nebula: this account is out of review budget.", observed_at=h.now)
    assert h.checkpoint(holder, name="round-1",
                        external_quota=[quota.pause_observation(allowance["resource_key"], pause)])["status"] == "ok"
    assert _release(h, holder, reason="pause published")["status"] == "ok"
    # The next work unit clears the checkpoint while the reviewer stays paused,
    # so the time every other session reads cannot live only in it.
    assert h.acquire(holder, allowance)["status"] == "ok"
    assert _participant(h, holder)["checkpoint"] is None
    refused = h.acquire(other, allowance)
    assert refused["error"] == "claim_conflict"
    assert refused["next_free_at"] == pause.next_free_at
    assert [(o["kind"], o["next_free_at"]) for o in _participant(h, holder)["external_quota"]] == [
        ("paused", pause.next_free_at)]


def test_a_read_by_quota_keys_holds_only_what_concerns_that_allowance(h):
    """#697: the check before spending an allowance is one small read, not the roster."""
    rabbit, other = _allowance("coderabbitai[bot]"), _allowance(UNKNOWN_REVIEWER)
    holder = h.register("holder", scope=[rabbit])
    observer = h.register("observer", scope=[rabbit, other])
    elsewhere = h.register("elsewhere", scope=[other])
    producer, consumer = h.register("producer"), h.register("consumer")
    assert h.acquire(holder, rabbit)["status"] == "ok"
    assert h.acquire(elsewhere, other)["status"] == "ok"
    assert h.acquire(producer, resource())["status"] == "ok"
    assert h.checkpoint(producer, artifacts=[_artifact(h, producer)])["status"] == "ok"
    assert h.apply(consumer, _intent([resource("consumer.py")], [_dependency(producer, consumer)]))["status"] == "ok"
    assert h.checkpoint(observer, external_quota=[_pause(h, "coderabbitai[bot]"),
                                                  _pause(h, UNKNOWN_REVIEWER)])["status"] == "ok"
    full = h.read()
    assert (len(full["participants"]), len(full["claims"])) == (5, 3)
    assert full["events"] and full["artifacts"] and full["dependencies"]
    # The spelling another platform surface uses names the same allowance.
    narrow = h.read(quota_keys=["GitHub.com/IEZhu:CodeRabbitAI"])
    # Newest evidence first: the holder published nothing, so the publisher leads.
    assert [p["participant_id"] for p in narrow["participants"]] == [observer["participant_id"], holder["participant_id"]]
    assert [(c["participant_id"], c["live"]) for c in narrow["claims"]] == [(holder["participant_id"], True)]
    observed = narrow["participants"][0]
    assert [(o["resource_key"], o["kind"]) for o in observed["external_quota"]] == [(rabbit["resource_key"], "paused")]
    # The pause of the other reviewer travelled in the same checkpoint.
    assert [o["resource_key"] for o in observed["checkpoint"]["external_quota"]] == [rabbit["resource_key"]]
    assert (narrow["artifacts"], narrow["dependencies"], narrow["events"]) == ([], [], [])
    assert narrow["snapshot_counts"]["participants"] == 2 and narrow["snapshot_counts"]["claims"] == 1
    # The stored participant keeps every observation; only the read narrows it.
    assert len(_participant(h, observer)["external_quota"]) == 2


def test_a_read_by_quota_keys_keeps_live_pauses_and_the_reviewers_last_word(h):
    """Finished publishers never retire, so only those whose observations still matter come back."""
    rabbit = _allowance("coderabbitai[bot]")
    start = h.now

    def publish(name, observation):
        actor = h.register(name, scope=[rabbit])
        assert h.checkpoint(actor, external_quota=[observation])["status"] == "ok"
        return actor["participant_id"]

    publish("passed", _pause(h, "coderabbitai[bot]", wait=600))
    h.now = start + 900
    waiting = publish("waiting", _pause(h, "coderabbitai[bot]", wait=7200))
    h.now = start + 1000
    publish("spent-earlier", quota.consumed_observation(rabbit["resource_key"], "reviewed on push", observed_at=h.now))
    h.now = start + 1800
    newest = publish("newest", _pause(h, "coderabbitai[bot]", wait=60))
    h.now = start + 1900
    spender = publish("spender", quota.consumed_observation(rabbit["resource_key"], "reviewed on push", observed_at=h.now))
    h.now = start + 2000
    narrow = h.read(quota_keys=[rabbit["resource_key"]])
    # Newest evidence first, so a first page holds the newest publishers.
    assert [p["participant_id"] for p in narrow["participants"]] == [spender, newest, waiting]


def test_a_read_by_quota_keys_orders_by_evidence_not_by_the_last_call(h):
    """A mail call moves last_seen without a revision, so paging must not depend on it."""
    rabbit = _allowance("coderabbitai[bot]")
    early = h.register("early", scope=[rabbit])
    assert h.checkpoint(early, name="early", external_quota=[_pause(h, "coderabbitai[bot]", wait=3600)])["status"] == "ok"
    h.now += 10
    late = h.register("late", scope=[rabbit])
    assert h.checkpoint(late, name="late", external_quota=[_pause(h, "coderabbitai[bot]", wait=3600)])["status"] == "ok"
    h.now += 10
    assert h.apply(early, {"kind": "heartbeat"})["status"] == "ok"
    assert _participant(h, early)["last_seen"] > _participant(h, late)["last_seen"]
    narrow = h.read(quota_keys=[rabbit["resource_key"]])
    assert [p["participant_id"] for p in narrow["participants"]] == [late["participant_id"], early["participant_id"]]


def test_a_read_by_quota_keys_at_a_pause_end_and_on_equal_evidence_times(h):
    rabbit = _allowance("coderabbitai[bot]")
    start = h.now
    first, second = h.register("first", scope=[rabbit]), h.register("second", scope=[rabbit])
    assert h.checkpoint(first, external_quota=[_pause(h, "coderabbitai[bot]", wait=600)])["status"] == "ok"
    assert h.checkpoint(second, external_quota=[_pause(h, "coderabbitai[bot]", wait=60)])["status"] == "ok"
    # The second pause ends now, so it is not ahead; of two equal evidence times the
    # pause stored first stays the newest.
    h.now = start + 60
    assert [p["participant_id"] for p in h.read(quota_keys=[rabbit["resource_key"]])["participants"]] == [
        first["participant_id"]]
    # The first pause has ended as well, and it is still the reviewer's last word.
    h.now = start + 600
    assert [p["participant_id"] for p in h.read(quota_keys=[rabbit["resource_key"]])["participants"]] == [
        first["participant_id"]]


def test_a_read_by_quota_keys_flags_the_live_claim_and_orders_holders_without_liveness(h):
    rabbit = _allowance("coderabbitai[bot]")
    live = h.register("live", scope=[rabbit])
    h.now += 1
    dead = h.register("dead", scope=[rabbit])
    assert h.acquire(dead, rabbit)["status"] == "ok"
    for _ in range(PAST_WINDOW_MINUTES):
        h.now += 60
        assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    assert h.acquire(live, rabbit)["status"] == "ok"
    narrow = h.read(quota_keys=[rabbit["resource_key"]])
    assert [(c["participant_id"], c["quarantined"], c["live"]) for c in narrow["claims"]] == [
        (live["participant_id"], False, True), (dead["participant_id"], True, False)]
    # Registered later, the lapsed holder comes first: liveness moves without a
    # revision, so the paged order does not use it.
    assert [p["participant_id"] for p in narrow["participants"]] == [dead["participant_id"], live["participant_id"]]
    # A read without quota_keys leaves the flag unset.
    assert {c.get("live") for c in h.read()["claims"]} == {None}


def test_a_read_by_quota_keys_flags_a_quarantined_claim_that_still_excludes_on_every_page(h):
    """A cancel request quarantines its holder's claim, and an allowance claim keeps excluding until that holder lapses."""
    rabbit, copilot = _allowance("coderabbitai[bot]"), _allowance("copilot-pull-request-reviewer[bot]")
    holder = h.register("holder", scope=[rabbit])
    assert h.acquire(holder, rabbit)["status"] == "ok"
    h.now += 10
    # Registered later, so its holder's record comes first.
    lapsed = h.register("lapsed", scope=[copilot])
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    assert h.acquire(lapsed, copilot, checkpoint=short)["status"] == "ok"
    # A holder that asks to cancel is suspected at once, live or not.
    for actor in (holder, lapsed):
        assert h.apply(actor, {"kind": "cancel", "reason": "stop the round"})["cancel_pending"]
    # The newer claim's holder lapsed 130 seconds after the first acquire; the
    # older claim's unit window runs until WINDOW after it.
    h.now += 200
    narrow = h.read(quota_keys=[rabbit["resource_key"], copilot["resource_key"]])
    assert all(claim["quarantined"] for claim in narrow["claims"]), narrow["claims"]
    spender = h.register("spender", scope=[rabbit, copilot])
    assert h.acquire(spender, rabbit)["error"] == "claim_conflict"
    assert [(c["participant_id"], c["live"]) for c in narrow["claims"]] == [
        (holder["participant_id"], True), (lapsed["participant_id"], False)]
    # Paged one participant at a time, every page still carries the blocker's claim.
    keys = [rabbit["resource_key"], copilot["resource_key"]]
    first = h.read(quota_keys=keys, limit=1)
    assert [p["participant_id"] for p in first["participants"]] == [lapsed["participant_id"]]
    second = h.read(quota_keys=keys, limit=1, offset=1, snapshot_time=first["snapshot_time"])
    assert [p["participant_id"] for p in second["participants"]] == [holder["participant_id"]]
    for page in (first, second):
        assert [(c["participant_id"], c["live"]) for c in page["claims"]] == [
            (holder["participant_id"], True), (lapsed["participant_id"], False)]
    assert (first["next_snapshot_offset"], second["next_snapshot_offset"]) == (1, None)
    # An ID filter leaves both holders out of the snapshot, not out of the decision.
    other = h.read(quota_keys=keys, participant_ids=[spender["participant_id"]])
    assert [(c["participant_id"], c["live"]) for c in other["claims"]] == [
        (holder["participant_id"], True), (lapsed["participant_id"], False)]
    assert other["participants"] == []


def test_a_read_by_quota_keys_pages_by_the_participants_not_by_the_claims(h):
    """The claims come whole, so they never ask for another page (review of d39fdf8)."""
    rabbit, copilot = _allowance("coderabbitai[bot]"), _allowance("copilot-pull-request-reviewer[bot]")
    holder = h.register("holder", scope=[rabbit, copilot])
    assert h.acquire(holder, rabbit, copilot)["status"] == "ok"
    page = h.read(quota_keys=[rabbit["resource_key"], copilot["resource_key"]], limit=1)
    assert [p["participant_id"] for p in page["participants"]] == [holder["participant_id"]]
    assert len(page["claims"]) == page["snapshot_counts"]["claims"] == 2
    assert (page["next_snapshot_offset"], page["snapshot_truncated"]) == (None, False)


def test_a_read_by_quota_keys_decides_live_at_its_snapshot_time(h):
    """A later page keeps the first page's time; only a fresh read sees a holder lapse since."""
    rabbit = _allowance("coderabbitai[bot]")
    start = h.now
    holder = h.register("holder", scope=[rabbit])
    publisher = h.register("publisher", scope=[rabbit])
    assert h.checkpoint(publisher, external_quota=[_pause(h, "coderabbitai[bot]", wait=7200)])["status"] == "ok"
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    assert h.acquire(holder, rabbit, checkpoint=short)["status"] == "ok"
    # Both are settled before the first page, so that no reconciliation moves
    # the revision between the pages: the holder's cancel request quarantines
    # its claim while it is still live, and the publisher, which holds
    # nothing, ends.
    assert h.apply(holder, {"kind": "cancel", "reason": "stop the round"})["cancel_pending"]
    assert h.apply(publisher, {"kind": "cancel", "reason": "pause published"})["cancelled"]
    keys = [rabbit["resource_key"]]
    h.now = start + 30
    first = h.read(quota_keys=keys, limit=1)
    assert [(c["participant_id"], c["quarantined"], c["live"]) for c in first["claims"]] == [
        (holder["participant_id"], True, True)]
    # The holder's 120 seconds have run out by now, and it made no call.
    h.now = start + 300
    second = h.read(quota_keys=keys, limit=1, offset=1, snapshot_time=first["snapshot_time"])
    assert second["revision"] == first["revision"]
    assert [c["live"] for c in second["claims"]] == [True]
    assert [c["live"] for c in h.read(quota_keys=keys)["claims"]] == [False]


def test_a_read_by_quota_keys_returns_no_events_and_keeps_the_cursor(h):
    rabbit = _allowance("coderabbitai[bot]")
    holder = h.register("holder", scope=[rabbit])
    assert h.acquire(holder, rabbit)["status"] == "ok"
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    full = h.read()
    latest = full["snapshot_cursor"]
    assert latest > 1
    # The read without the filter is unchanged: it pages events as before.
    assert (full["next_cursor"], full["has_more_events"]) == (latest, False)
    assert h.read(limit=1)["has_more_events"] is True
    fresh = h.read(quota_keys=[rabbit["resource_key"]])
    assert (fresh["events"], fresh["next_cursor"], fresh["has_more_events"]) == ([], max(0, fresh["minimum_cursor"]), False)
    behind = h.read(cursor=1, quota_keys=[rabbit["resource_key"]])
    assert (behind["events"], behind["next_cursor"], behind["has_more_events"]) == ([], 1, False)


def test_a_read_by_quota_keys_keeps_the_open_agreements_and_live_waiters_naming_the_allowance(h):
    rabbit, file = _allowance("coderabbitai[bot]"), resource("src/a.py")
    owner, peer = h.register("owner", scope=[rabbit, file]), h.register("peer", scope=[rabbit, file])
    waiting = h.register("waiting", scope=[rabbit])
    assert h.apply(owner, h.proposal([owner, peer], name="allowance",
                                     resources=[{**rabbit, "owner": owner["participant_id"]}]))["status"] == "ok"
    assert h.apply(owner, h.proposal([owner, peer], name="files",
                                     resources=[{**file, "owner": owner["participant_id"]}]))["status"] == "ok"
    ended = h.apply(owner, h.proposal([owner, peer], name="ended",
                                      resources=[{**rabbit, "owner": owner["participant_id"]}]))["agreement"]
    assert h.apply(peer, {"kind": "reject", "agreement_id": "ended", "reason": "not needed",
                          "proposal_revision": ended["proposal_revision"]})["status"] == "ok"
    assert h.apply(waiting, _intent([rabbit]))["status"] == "ok"
    assert h.apply(peer, _intent([file]))["status"] == "ok"
    narrow = h.read(quota_keys=[rabbit["resource_key"]])
    assert [a["agreement_id"] for a in narrow["agreements"]] == ["allowance"]
    assert [t["participant_id"] for t in narrow["ready"]] == [waiting["participant_id"]]
    assert [p["participant_id"] for p in narrow["participants"]] == [waiting["participant_id"]]
    # The other filters still apply, and the queue follows the participants kept.
    both = h.read(quota_keys=[rabbit["resource_key"]], participant_ids=[owner["participant_id"]])
    assert (both["participants"], both["ready"]) == ([], [])
    # A session that went quiet while waiting no longer counts as waiting.
    h.now += 3600
    later = h.read(quota_keys=[rabbit["resource_key"]])
    assert (later["participants"], later["ready"]) == ([], [])


def test_a_read_refuses_a_quota_key_that_is_not_an_allowance_key(h):
    with pytest.raises(ValueError):
        h.read(quota_keys=["src/a.py"])


def test_a_lapsed_allowance_frees_an_agreement_assignment(h):
    allowance, file = _allowance(UNKNOWN_REVIEWER), resource("src/a.py")
    scope = [allowance, file]
    dead, live = h.register("dead", scope=scope), h.register("live", scope=scope)
    assigned = [{**allowance, "owner": dead["participant_id"]}, {**file, "owner": dead["participant_id"]}]
    agreement = h.apply(dead, h.proposal([dead, live], resources=assigned))["agreement"]
    h.ack(dead, agreement)
    assert h.ack(live, agreement)["agreement"]["state"] == "committed"
    assert h.acquire(dead, allowance, file, agreement_id="agreement")["status"] == "ok"
    for _ in range(PAST_WINDOW_MINUTES):
        h.now += 60
        assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    # The assignment outlives the holder's heartbeat, so the allowance has to
    # stop excluding here too, while the file assignment still holds.
    assert h.acquire(live, file)["error"] == "claim_conflict"
    assert h.acquire(live, allowance)["status"] == "ok"


def _pause(h, reviewer, *, observed_at=None, wait=3600.0):
    key = quota.quota_key("github.com", "IEZhu", reviewer)
    pause = quota.observed_pause(reviewer, "limit reached for this account", observed_at=observed_at or h.now,
                                 default_seconds=wait)
    return quota.pause_observation(key, pause)


def test_an_observation_dated_past_the_coordinator_clock_is_refused(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder = h.register("holder", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    # A client reads the platform's own time, so some skew is tolerated.
    near = _pause(h, UNKNOWN_REVIEWER, observed_at=h.now + 60)
    assert h.checkpoint(holder, name="near", external_quota=[near])["status"] == "ok"
    future = _pause(h, UNKNOWN_REVIEWER, observed_at=h.now + 86400)
    refused = h.checkpoint(holder, name="future", external_quota=[future])
    assert refused["error"] == "invalid_request"
    other = h.register("other", scope=[allowance])
    assert h.acquire(other, allowance)["next_free_at"] == near["next_free_at"]


def test_the_newest_evidence_wins_not_the_newest_publication(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder, other = h.register("holder", scope=[allowance]), h.register("other", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    newer = _pause(h, UNKNOWN_REVIEWER, observed_at=h.now, wait=3600.0)
    older = _pause(h, UNKNOWN_REVIEWER, observed_at=h.now - 100, wait=60.0)
    assert h.checkpoint(holder, name="newer", external_quota=[newer])["status"] == "ok"
    # A session may read an older response after a newer one; the later
    # publication must not shorten the wait every other session repeats.
    assert h.checkpoint(holder, name="older", external_quota=[older])["status"] == "ok"
    assert h.acquire(other, allowance)["next_free_at"] == newer["next_free_at"]
    published = _participant(h, holder)["external_quota"]
    assert [observation["observed_at"] for observation in published] == [newer["observed_at"]]


def test_the_published_bound_drops_spent_records_before_a_live_pause(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    others = [_allowance(f"reviewer-{index}") for index in range(49)]
    scope = [allowance, *others]
    holder, other = h.register("holder", scope=scope), h.register("other", scope=scope)
    assert h.acquire(holder, allowance)["status"] == "ok"
    spent = [quota.consumed_observation(record["resource_key"], "an automatic review nobody requested",
                                        observed_at=h.now + index)
             for index, record in enumerate([allowance, *others])]
    assert h.checkpoint(holder, name="spent", external_quota=spent)["status"] == "ok"
    live = _pause(h, UNKNOWN_REVIEWER)
    assert h.checkpoint(holder, name="live", external_quota=[live])["status"] == "ok"
    published = _participant(h, holder)["external_quota"]
    # Fifty keys and fifty one records, because a pause and a spent record of
    # one allowance are two: the record that goes is never the live pause.
    assert len(published) == 50
    assert live in published
    assert h.acquire(other, allowance)["next_free_at"] == live["next_free_at"]
    crowd = [_pause(h, f"reviewer-{index}", observed_at=h.now + index) for index in range(49)]
    assert h.checkpoint(holder, name="crowd", external_quota=crowd)["status"] == "ok"
    assert len([o for o in _participant(h, holder)["external_quota"] if o["kind"] == "paused"]) == 50


def test_a_lapsed_assignee_does_not_block_a_new_agreement(h):
    allowance, file = _allowance(UNKNOWN_REVIEWER), resource("src/a.py")
    scope = [allowance, file]
    dead, peer = h.register("dead", scope=scope), h.register("peer", scope=scope)
    old = h.apply(dead, h.proposal([dead, peer], resources=[{**allowance, "owner": dead["participant_id"]},
                                                            {**file, "owner": dead["participant_id"]}]))["agreement"]
    h.ack(dead, old)
    assert h.ack(peer, old)["agreement"]["state"] == "committed"
    fresh_a, fresh_b = h.register("fresh-a", scope=scope), h.register("fresh-b", scope=scope)
    for _ in range(3):
        h.now += 60
        for live in (peer, fresh_a, fresh_b):
            assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    # The lapsed session's assignment cannot keep agreement coordination shut
    # for the allowance, while its file assignment still does.
    blocked = h.apply(fresh_a, h.proposal([fresh_a, fresh_b], name="files",
                                          resources=[{**file, "owner": fresh_a["participant_id"]}]))["agreement"]
    h.ack(fresh_a, blocked)
    assert h.ack(fresh_b, blocked)["error"] == "claim_conflict"
    allowed = h.apply(fresh_a, h.proposal([fresh_a, fresh_b], name="allowance",
                                          resources=[{**allowance, "owner": fresh_a["participant_id"]}]))["agreement"]
    h.ack(fresh_a, allowed)
    assert h.ack(fresh_b, allowed)["agreement"]["state"] == "committed"


def test_only_a_pause_contributes_a_published_next_free_time():
    key = "github.com/iezhu:coderabbitai"
    holder = {"external_quota": [
        {"resource_key": key, "kind": "consumed", "evidence": "spent", "observed_at": 1000.0,
         "next_free_at": 9000.0, "wait_source": None},
        {"resource_key": key, "kind": "paused", "evidence": "limit reached", "observed_at": 1000.0,
         "next_free_at": 4600.0, "wait_source": "default"}]}
    # The model refuses a consumed record that carries a time, and the reader
    # does not lean on that alone: a row stored before the rule would still be
    # read, and only a pause may say when the reviewer is free again.
    assert _published_next_free(holder, key) == 4600.0


def test_a_lapsed_allowance_does_not_block_a_handoff_commit(h):
    allowance, file = _allowance(UNKNOWN_REVIEWER), resource("src/a.py")
    scope = [allowance, file]
    dead = h.register("dead", scope=scope)
    assert h.acquire(dead, allowance, file)["status"] == "ok"
    old, new = h.register("old", scope=scope), h.register("new", scope=scope)
    assert h.checkpoint(old, name="cp")["status"] == "ok"
    for _ in range(PAST_WINDOW_MINUTES):
        h.now += 60
        for live in (old, new):
            assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    # The handoff branch checks claims of its own, so the lapse exception has
    # to hold there as well: a dead session's allowance claim excludes nobody,
    # while its file claim still does, because its edits are in the checkout.
    files = h.apply(old, h.proposal([old, new], name="files", owner=old, pattern="handoff",
                                    resources=[{**file, "owner": old["participant_id"]}]))["agreement"]
    h.ack(old, files)
    assert h.ack(new, files, accepted_checkpoint="cp")["error"] == "claim_conflict"
    quota_handoff = h.apply(old, h.proposal([old, new], name="allowance", owner=old, pattern="handoff",
                                            resources=[{**allowance, "owner": old["participant_id"]}]))["agreement"]
    h.ack(old, quota_handoff)
    assert h.ack(new, quota_handoff, accepted_checkpoint="cp")["agreement"]["state"] == "committed"


def test_an_observation_about_an_unregistered_allowance_is_refused(h):
    allowance, foreign = _allowance(UNKNOWN_REVIEWER), _allowance("coderabbitai[bot]")
    holder = h.register("holder", scope=[allowance])
    assert h.acquire(holder, allowance)["status"] == "ok"
    # Every session reads published observations and holds its request on them,
    # so a session could otherwise pause a reviewer it never registered and
    # suppress allowance it has nothing to do with.
    refused = h.checkpoint(holder, name="foreign", external_quota=[
        quota.pause_observation(foreign["resource_key"], quota.observed_pause(
            "coderabbitai[bot]", "limit reached", observed_at=h.now))])
    assert refused["error"] == "scope_denied"
    assert h.checkpoint(holder, name="own", external_quota=[_pause(h, UNKNOWN_REVIEWER)])["status"] == "ok"
    assert not _participant(h, holder)["external_quota"] or [
        o["resource_key"] for o in _participant(h, holder)["external_quota"]] == [allowance["resource_key"]]


def test_the_live_pause_bound_cannot_be_exceeded_while_scope_shares_it():
    # Publishing is scope bound and a scope holds at most MAX_ITEMS resources,
    # so a participant cannot carry more live pauses than the published list
    # allows. That is why the bound check in _checkpoint cannot be reached, and
    # this pins the two facts that make it so: if either bound moves on its
    # own, the guard becomes reachable and this test says where to look.
    from src.cooperation import models, service
    assert service.MAX_ITEMS is models.MAX_ITEMS
    scope = [quota.resource(quota.quota_key("github.com", "IEZhu", f"reviewer-{index}"))
             for index in range(models.MAX_ITEMS + 1)]
    with pytest.raises(ValueError, match="scope"):
        parse_register({"protocol": PROTOCOL, "checkout_path": "/tmp", "task_id": "too-wide",
                        "attempt_id": "1", "root_task_id": "too-wide", "scope": scope})
    assert len(parse_register({"protocol": PROTOCOL, "checkout_path": "/tmp", "task_id": "at-the-bound",
                               "attempt_id": "1", "root_task_id": "at-the-bound",
                               "scope": scope[:-1]}).scope) == models.MAX_ITEMS


def test_a_recovered_holder_does_not_block_the_session_that_took_its_allowance(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    dead, peer = h.register("dead", scope=[allowance]), h.register("peer", scope=[allowance])
    held = h.apply(dead, h.proposal([dead, peer], resources=[
        {**allowance, "owner": dead["participant_id"]}]))["agreement"]
    h.ack(dead, held)
    assert h.ack(peer, held)["agreement"]["state"] == "committed"
    assert h.acquire(dead, allowance, agreement_id="agreement")["status"] == "ok"
    taker, witness = h.register("taker", scope=[allowance]), h.register("witness", scope=[allowance])
    for _ in range(PAST_WINDOW_MINUTES):
        h.now += 60
        for live in (peer, taker, witness):
            assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    fresh = h.apply(taker, h.proposal([taker, witness], name="fresh", resources=[
        {**allowance, "owner": taker["participant_id"]}]))["agreement"]
    h.ack(taker, fresh)
    assert h.ack(witness, fresh)["agreement"]["state"] == "committed"
    # The holder comes back: recovery advances its generation and leaves the
    # old agreement suspended behind it. Its assignment must stop excluding
    # the session that took the allowance while it was away, or the two block
    # each other for good, since the holder cannot acquire through a suspended
    # agreement either.
    assert h.recover(dead)["status"] == "ok"
    assert h.apply(dead, {"kind": "heartbeat"})["status"] == "ok"
    assert h.acquire(taker, allowance, agreement_id="fresh")["status"] == "ok"
    # A file assignment from the same recovered holder keeps excluding.
    file = resource("src/a.py")
    other_dead = h.register("other-dead", scope=[file])
    neighbour = h.register("neighbour", scope=[file])
    files = h.apply(other_dead, h.proposal([other_dead, neighbour], name="files", resources=[
        {**file, "owner": other_dead["participant_id"]}]))["agreement"]
    h.ack(other_dead, files)
    assert h.ack(neighbour, files)["agreement"]["state"] == "committed"
    assert h.acquire(other_dead, file, agreement_id="files")["status"] == "ok"
    assert h.recover(other_dead)["status"] == "ok"
    assert h.acquire(neighbour, file)["error"] == "claim_conflict"


# Two sessions that act only at their turn boundaries, as every Claude Code
# session does, are never both live inside one 120-second window: each comes
# back past the heartbeat deadline and recovers into a new generation before it
# can act. On 2026-11-26 agreement docs-status-vs-workmap-readme-1 expired after
# one acknowledgement, and its second revision was refused with stale_generation.
TURN_GAP = 600.0  # ten minutes between one session's turns


def _bindings(agreement):
    return {binding["participant_id"]: binding["generation"] for binding in agreement["task_bindings"]}


def test_turn_based_sessions_commit_an_agreement_minutes_apart_across_a_recover(h):
    peer = h.register("peer")
    h.now += TURN_GAP
    proposer = h.register("proposer")
    # The proposer proposes and consents in one batch while its peer is quiet.
    proposed = h.apply(proposer, h.proposal([proposer, peer]))
    assert proposed["status"] == "ok", proposed
    proposed = proposed["agreement"]
    assert h.ack(proposer, proposed)["acknowledged"] == [proposer["participant_id"]]
    # The peer's next turn comes minutes later: it recovers first, then consents.
    h.now += TURN_GAP
    assert h.recover(peer)["status"] == "ok"
    assert peer["generation"] == 2
    committed = h.ack(peer, proposed)
    assert committed["status"] == "ok", committed
    assert sorted(committed["acknowledged"]) == sorted([proposer["participant_id"], peer["participant_id"]])
    agreement = committed["agreement"]
    # The proposer has gone quiet meanwhile, so the agreement is born suspended,
    # as a live commit would become two minutes later, and it records the
    # generation each party consented from.
    assert (agreement["state"], agreement["reason"]) == ("suspended", "heartbeat_overdue")
    assert _bindings(agreement) == {proposer["participant_id"]: 1, peer["participant_id"]: 2}
    # Its assignment holds against everyone else and admits its owner, who
    # recovers at its own next turn and acquires without naming the agreement.
    other = h.register("other")
    assert h.acquire(other)["error"] == "claim_conflict"
    h.now += TURN_GAP
    assert h.recover(proposer)["status"] == "ok"
    assert h.acquire(proposer)["status"] == "ok"


def test_a_peers_quiet_spell_does_not_void_consent_inside_the_window(h):
    # The same half without the window: a coordinator restart that neither
    # party answers in time makes both suspect before the default deadline. The
    # earlier consent still counts, and the peer that recovered first consents
    # from its new generation.
    proposer, peer = h.register("proposer"), h.register("peer")
    proposed = h.apply(proposer, h.proposal([proposer, peer]))["agreement"]
    assert h.ack(proposer, proposed)["status"] == "ok"
    h.service.close()
    h.service.start()
    h.now += RECONNECT_WINDOW_SECONDS + 1
    assert h.recover(peer)["status"] == "ok"
    committed = h.ack(peer, proposed)
    assert committed["status"] == "ok", committed
    assert (committed["agreement"]["state"], committed["agreement"]["reason"]) == ("suspended", "coordinator_restart")


def test_a_recovery_after_consenting_leaves_that_consent_behind(h):
    proposer, peer = h.register("proposer"), h.register("peer")
    proposed = h.apply(proposer, h.proposal([proposer, peer]))["agreement"]
    assert h.ack(proposer, proposed)["status"] == "ok"
    h.now += TURN_GAP
    # The proposer comes back first and recovers; its new generation has not
    # consented to anything, so the peer cannot commit on the old consent.
    assert h.recover(proposer)["status"] == "ok"
    assert h.recover(peer)["status"] == "ok"
    before = h.read()["agreements"]
    refused = h.ack(peer, proposed)
    assert (refused.get("error"), refused.get("participant_id")) == ("stale_generation", proposer["participant_id"]), refused
    assert h.read()["agreements"] == before
    # Consenting again from the new generation is what lets the peer commit.
    assert h.ack(proposer, proposed)["status"] == "ok"
    committed = h.ack(peer, proposed)
    assert committed["agreement"]["state"] == "committed", committed
    assert _bindings(committed["agreement"]) == {proposer["participant_id"]: 2, peer["participant_id"]: 2}


def test_an_allowance_assigned_to_a_peer_that_recovered_before_consenting_still_excludes(h):
    # The commit binds the consenting generation, which the assignment checks
    # read: the proposal's older reading would free the allowance at once.
    allowance = _allowance(UNKNOWN_REVIEWER)
    proposer, owner = h.register("proposer", scope=[allowance]), h.register("owner", scope=[allowance])
    proposed = h.apply(proposer, h.proposal([proposer, owner], resources=[
        {**allowance, "owner": owner["participant_id"]}]))["agreement"]
    assert h.ack(proposer, proposed)["status"] == "ok"
    assert h.recover(owner)["status"] == "ok"
    committed = h.ack(owner, proposed)
    assert committed["agreement"]["state"] == "committed", committed
    taker = h.register("taker", scope=[allowance])
    assert h.acquire(taker, allowance)["error"] == "claim_conflict"
    assert h.acquire(owner, allowance, agreement_id="agreement")["status"] == "ok"


def test_a_party_that_recovers_after_the_commit_cannot_execute_on_its_old_consent(h):
    writer, reviewer = h.register("writer"), h.register("reviewer")
    proposed = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    assert h.ack(writer, proposed)["status"] == "ok"
    assert h.ack(reviewer, proposed)["agreement"]["state"] == "committed"
    # A recovery from a live state leaves the agreement committed, but the new
    # generation never consented to it, so it cannot work under it.
    assert h.recover(writer)["status"] == "ok"
    refused = h.acquire(writer, agreement_id="agreement")
    assert (refused.get("error"), refused.get("participant_id")) == ("stale_generation", writer["participant_id"]), refused


@pytest.mark.parametrize("confirmed_by", [None, "a call", "a renewal"])
def test_a_party_that_recovers_after_the_commit_cannot_complete_the_agreement_on_its_old_consent(h, confirmed_by):
    # An agreement with no claims and no artifact contracts completes on the
    # parties' release-ready checkpoints alone, so a checkpoint is the one way
    # the new generation could use the consent its stopped execution gave.
    with _through(h, PROCESS):
        writer, reviewer = h.register("writer"), h.register("reviewer")
        proposed = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
        assert h.ack(writer, proposed)["status"] == "ok"
        assert h.ack(reviewer, proposed)["agreement"]["state"] == "committed"
    if confirmed_by:
        # Both parties are confirmed in the new epoch first, so the recover
        # is an ordinary one of the current epoch and suspends nothing.
        _restart(h, down=600)
        if confirmed_by == "a renewal":
            assert h.service.renew_lease(PROCESS)["renewed"] == 2
        else:
            for party in (writer, reviewer):
                assert h.apply(party, {"kind": "heartbeat"})["status"] == "ok"
    assert h.recover(writer)["status"] == "ok"
    assert [a["state"] for a in h.read()["agreements"]] == ["committed"]
    passed = [{"name": "checks", "status": "passed"}]
    request = h.request(writer, {"kind": "checkpoint", "checkpoint_id": "cp", "release_ready": True,
                                 "agreement_id": "agreement", "checks": passed})
    before = h.read()
    refused = h.service.apply(request, writer["identity"])
    assert (refused.get("error"), refused.get("participant_id")) == ("stale_generation", writer["participant_id"]), refused
    assert "consent behind" in refused["message"]
    assert h.read() == before
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT 1 FROM receipts WHERE operation_id=?", (request.operation_id,)).fetchone() is None
    # The reviewer, on the generation that consented, still checkpoints, and
    # the agreement waits for a writer checkpoint that cannot come.
    assert h.checkpoint(reviewer, agreement_id="agreement", checks=passed)["status"] == "ok"
    assert [a["state"] for a in h.read()["agreements"]] == ["checkpointed"]


def test_a_relayed_checkpoint_needs_the_consent_of_the_child_it_is_recorded_for(h):
    parent = h.register("parent")
    child = h.register("child", parent=parent, scope=[resource()], communication_mode="parent_relay")
    relay = {"subject_id": child["participant_id"], "expected_generation": child["generation"]}
    proposal = h.apply(parent, h.proposal([parent, child]))["agreement"]
    assert h.ack(parent, proposal)["status"] == "ok"
    ack = {"kind": "acknowledge", "agreement_id": "agreement", "proposal_revision": 1,
           "terms_digest": proposal["terms_digest"], "acceptance_mode": "parent_relay"}
    assert h.apply(parent, ack, **relay)["agreement"]["state"] == "committed"
    # The binding checked is the child's, the subject of the relayed call, not
    # the relaying parent's.
    checkpoint = {"kind": "checkpoint", "checkpoint_id": "cp", "release_ready": True, "agreement_id": "agreement",
                  "checks": [{"name": "checks", "status": "passed"}]}
    assert h.apply(parent, checkpoint, **relay)["status"] == "ok"
    recovered = h.recover(parent, subject=child, reconciliation={"checkpoint_id": "cp", "inspected": True,
                                                                 "summary": "dirty state inspected"})
    assert recovered["status"] == "ok", recovered
    relay["expected_generation"] = recovered["generation"]
    request = h.request(parent, {**checkpoint, "checkpoint_id": "cp2"}, **relay)
    before = h.read()
    refused = h.service.apply(request, parent["identity"])
    assert (refused.get("error"), refused.get("participant_id")) == ("stale_generation", child["participant_id"]), refused
    assert "consent behind" in refused["message"]
    assert h.read() == before
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT 1 FROM receipts WHERE operation_id=?", (request.operation_id,)).fetchone() is None



def test_a_checkpoint_an_older_coordinator_took_on_left_behind_consent_never_completes_the_agreement(h, monkeypatch):
    """Completion checks consent itself: an upgrade carries such a checkpoint, and a start no longer suspends (#901)."""
    writer, reviewer = h.register("writer"), h.register("reviewer")
    proposed = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    assert h.ack(writer, proposed)["status"] == "ok"
    assert h.ack(reviewer, proposed)["agreement"]["state"] == "committed"
    assert h.recover(writer)["status"] == "ok"
    passed = [{"name": "checks", "status": "passed"}]
    # A coordinator from before the binding check accepted this checkpoint of
    # the recovered generation toward the agreement it never consented to.
    with monkeypatch.context() as older:
        older.setattr(CooperationService, "_check_bindings", lambda *args, **kwargs: None)
        assert h.checkpoint(writer, agreement_id="agreement", checks=passed)["status"] == "ok"
    assert [a["state"] for a in h.read()["agreements"]] == ["checkpointed"]
    # The upgrade starts the current coordinator, which suspends nothing, and
    # the reviewer's checkpoint is the last one the agreement waits for.
    _restart(h, down=60)
    assert h.checkpoint(reviewer, agreement_id="agreement", checks=passed)["status"] == "ok"
    (agreement,) = h.read()["agreements"]
    assert (agreement["state"], agreement.get("terminal_at")) == ("checkpointed", None)


@pytest.mark.parametrize("missed", [False, True])
def test_a_checkpoint_from_before_a_revision_does_not_complete_the_revised_agreement(h, missed):
    """The reviewer checkpointed under revision 1. A start no longer makes it recover, which used to clear that
    checkpoint (#901), and revision 2 gives it other work and lets the writer wait for its artifact."""
    writer, reviewer, stranger = h.register("writer"), h.register("reviewer"), h.register("stranger")
    passed = [{"name": "checks", "status": "passed"}]
    first = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    assert h.ack(writer, first)["status"] == h.ack(reviewer, first)["status"] == "ok"
    assert h.checkpoint(reviewer, checkpoint_id="r1", agreement_id="agreement", checks=passed)["status"] == "ok"
    _restart(h, down=30)
    for _ in range(3 if missed else 1):  # the writer's window closes, or it recovers inside it
        for party in (reviewer, stranger):
            assert h.apply(party, {"kind": "heartbeat"})["status"] == "ok"
        h.now += 61 if missed else 0
    h.read()
    assert h.recover(writer)["status"] == "ok"
    assert [a["state"] for a in h.read()["agreements"]] == ["suspended"]
    new = {**resource("new.py"), "owner": reviewer["participant_id"]}
    second = h.proposal([writer, reviewer], resources=[new], dependencies=[
        {"producer_task": "reviewer", "consumer_task": "writer", "artifact_id": "report"}])
    second.update(proposal_revision=2, supersedes=1)
    second = h.apply(writer, second)["agreement"]
    assert h.ack(writer, second)["status"] == "ok"
    assert h.ack(reviewer, second)["agreement"]["state"] == "committed"
    assert h.checkpoint(writer, checkpoint_id="w2", agreement_id="agreement", checks=passed)["status"] == "ok"
    (agreement,) = h.read()["agreements"]
    assert (agreement["state"], agreement["terminal_at"]) == ("checkpointed", None)
    # What the revision gave the reviewer stays the reviewer's, and the writer still waits for the artifact.
    assert h.acquire(stranger, resource("new.py")).get("error") == "claim_conflict"
    assert h.acquire(writer, agreement_id="agreement").get("error") == "dependency_wait"
    # Once the reviewer has recorded under the revision too, the agreement completes as any other.
    assert h.checkpoint(reviewer, checkpoint_id="r2", agreement_id="agreement", checks=passed)["status"] == "ok"
    assert [a["state"] for a in h.read()["agreements"]] == ["completed"]


def test_after_a_revision_every_party_records_its_checkpoint_again_without_any_restart(h):
    """A plain lapse of one party is enough, and the revision that follows repeats the terms."""
    writer, reviewer = h.register("writer"), h.register("reviewer")
    passed = [{"name": "checks", "status": "passed"}]
    first = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    assert h.ack(writer, first)["status"] == h.ack(reviewer, first)["status"] == "ok"
    assert h.checkpoint(reviewer, checkpoint_id="r1", agreement_id="agreement", checks=passed)["status"] == "ok"
    # The writer goes quiet past its 120 seconds while the reviewer keeps calling.
    for _ in range(2):
        h.now += 61
        assert h.apply(reviewer, {"kind": "heartbeat"})["status"] == "ok"
    assert _state(h, writer) == ("suspect", "heartbeat_overdue", h.service.epoch)
    assert h.recover(writer)["status"] == "ok"
    second = h.apply(writer, {**h.proposal([writer, reviewer]), "proposal_revision": 2, "supersedes": 1})["agreement"]
    assert second["terms_digest"] == first["terms_digest"]
    assert h.ack(writer, second)["status"] == "ok"
    assert h.ack(reviewer, second)["agreement"]["state"] == "committed"
    assert h.checkpoint(writer, checkpoint_id="w2", agreement_id="agreement", checks=passed)["status"] == "ok"
    # The reviewer's checkpoint belongs to revision 1, so the agreement still waits for it.
    assert [a["state"] for a in h.read()["agreements"]] == ["checkpointed"]
    assert h.checkpoint(reviewer, checkpoint_id="r2", agreement_id="agreement", checks=passed)["status"] == "ok"
    assert [a["state"] for a in h.read()["agreements"]] == ["completed"]


def test_an_agreement_completes_on_consent_given_after_a_recovery(h):
    """Completion compares each party with its binding, not with its first generation."""
    writer, reviewer = h.register("writer"), h.register("reviewer")
    proposed = h.apply(writer, h.proposal([writer, reviewer]))["agreement"]
    assert h.ack(writer, proposed)["status"] == "ok"
    # The reviewer recovers while the agreement is still proposed and consents
    # from its new generation, so its binding is generation 2.
    assert h.recover(reviewer)["status"] == "ok"
    assert reviewer["generation"] == 2
    assert h.ack(reviewer, proposed)["agreement"]["state"] == "committed"
    passed = [{"name": "checks", "status": "passed"}]
    assert h.checkpoint(writer, agreement_id="agreement", checks=passed)["status"] == "ok"
    assert h.checkpoint(reviewer, agreement_id="agreement", checks=passed)["status"] == "ok"
    (agreement,) = h.read()["agreements"]
    assert agreement["state"] == "completed"
    assert {b["participant_id"]: b["generation"] for b in agreement["task_bindings"]}[reviewer["participant_id"]] == 2

def test_two_recovered_consenters_can_each_renew_their_consent(h):
    # Renewing consent never waits on another party's recovery; only the final
    # acknowledgement needs every earlier consent current.
    first, second, last = h.register("first"), h.register("second"), h.register("last")
    proposed = h.apply(first, h.proposal([first, second, last]))["agreement"]
    assert h.ack(first, proposed)["status"] == "ok"
    assert h.ack(second, proposed)["status"] == "ok"
    h.now += TURN_GAP
    for party in (first, second, last):
        assert h.recover(party)["status"] == "ok"
    refused = h.ack(last, proposed)
    assert refused.get("error") == "stale_generation", refused
    assert refused.get("participant_id") in (first["participant_id"], second["participant_id"]), refused
    assert h.ack(first, proposed)["acknowledged"] == sorted([first["participant_id"], second["participant_id"]])
    assert h.ack(second, proposed)["status"] == "ok"
    committed = h.ack(last, proposed)
    assert committed["agreement"]["state"] == "committed", committed
    assert set(_bindings(committed["agreement"]).values()) == {2}


# acquire advertises checkpoint_due, max_interval_seconds after the call, and a
# caller plans its work unit against that time. Liveness used to be a fixed 120
# seconds after the last successful call, so a holder that checkpointed or
# released two to five minutes after its acquire, inside the advertised window,
# was already suspect and was refused with stale_generation until it recovered
# (#628).
@pytest.mark.parametrize(("checkpoint_at", "release_at"), [(150.0, 150.0), (0.0, 290.0), (220.0, 290.0)])
def test_a_holder_checkpoints_and_releases_inside_the_advertised_window(h, checkpoint_at, release_at):
    holder = h.register("holder")
    start = h.now
    claim = h.acquire(holder)["claims"][0]
    assert claim["checkpoint_due"] == start + WINDOW
    h.now = start + checkpoint_at
    # Another session's read reconciles the journal first, as on a busy checkout.
    assert h.read()["claims"][0]["quarantined"] is False
    checkpoint = h.checkpoint(holder)
    assert checkpoint["status"] == "ok", checkpoint
    h.now = start + release_at
    assert h.read()["claims"][0]["quarantined"] is False
    released = _release(h, holder)
    assert released["status"] == "ok", released
    assert _participant(h, holder)["status"] == "active"


def test_releasing_early_does_not_shorten_the_window(h):
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    assert h.checkpoint(holder)["status"] == "ok"
    assert _release(h, holder)["status"] == "ok"
    # Past 120 seconds after the release, still inside the released unit's window:
    # finishing sooner must not cost the participant the next acquire.
    h.now = start + 200
    acquired = h.acquire(holder, resource("next.py"))
    assert acquired["status"] == "ok", acquired


def test_past_its_window_a_holder_keeps_the_heartbeat_cadence(h):
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    h.now = start + 250
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    # Past checkpoint_due a call within 120 seconds of the last one still keeps
    # the holder live, and the heartbeat says that the checkpoint is overdue.
    h.now = start + 250 + 120
    late = h.apply(holder, {"kind": "heartbeat"})
    assert late["status"] == "ok", late
    assert late["checkpoint_required"]
    # A heartbeat does not renew the whole window: 121 quiet seconds are too many.
    h.now += 121
    assert h.apply(holder, {"kind": "heartbeat"})["error"] == "stale_generation"


def test_a_window_shorter_than_the_heartbeat_deadline_keeps_the_deadline(h):
    holder = h.register("holder")
    start = h.now
    claim = h.acquire(holder, checkpoint={"trigger": "unit done", "max_interval_seconds": 60})["claims"][0]
    assert claim["checkpoint_due"] == start + 60
    h.now = start + 120
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    h.now += 121
    assert h.apply(holder, {"kind": "heartbeat"})["error"] == "stale_generation"


def test_a_holder_that_stops_calling_is_suspected_when_its_window_closes(h):
    allowance, file = _allowance(UNKNOWN_REVIEWER), resource("src/a.py")
    dead, live = h.register("dead", scope=[allowance, file]), h.register("live", scope=[allowance, file])
    due = h.acquire(dead, allowance, file)["claims"][0]["checkpoint_due"]
    while h.now + 60 < due:
        h.now += 60
        assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    h.now = due
    assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    # Up to its checkpoint_due a silent holder may still be at work, so even
    # its allowance keeps excluding.
    assert _participant(h, dead)["status"] == "active"
    assert h.acquire(live, allowance)["error"] == "claim_conflict"
    h.now = due + 1
    assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
    suspect = _participant(h, dead)
    assert (suspect["status"], suspect["reason"]) == ("suspect", "heartbeat_overdue")
    assert all(claim["quarantined"] for claim in h.read()["claims"])
    # From here on exactly as before: the file claim holds, the allowance frees.
    assert h.acquire(live, file)["error"] == "claim_conflict"
    assert h.acquire(live, allowance)["status"] == "ok"
    # The refusal names whose liveness lapsed and why, not only the generation.
    refused = h.checkpoint(dead)
    assert _suspected(refused, dead), refused


def test_a_quarantined_allowance_excludes_until_its_holders_window_closes(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder, other = h.register("holder", scope=[allowance]), h.register("other", scope=[allowance])
    start = h.now
    assert h.acquire(holder, allowance)["status"] == "ok"
    assert h.apply(holder, {"kind": "cancel", "reason": "stop this round"})["cancel_pending"] is True
    # Quarantined at once, yet the holder may still be finishing the round it
    # declared: its allowance excludes for as long as that window is open,
    # its last second included.
    for at in (100.0, 200.0, WINDOW):
        h.now = start + at
        assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
        assert h.acquire(other, allowance)["error"] == "claim_conflict"
    h.now = start + WINDOW + 1
    assert h.acquire(other, allowance)["status"] == "ok"


def test_recovery_ends_the_work_units_window(h):
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    h.service.close()
    h.service.start()
    assert h.recover(holder)["status"] == "ok"
    # Recovery deletes the row: the generation check would ignore it as well,
    # but the table keeps no window that no generation can use.
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM participant_windows WHERE participant_id=?",
                          (holder["participant_id"],)).fetchone()[0] == 0
    # The recovered generation holds nothing and never acquired: the released
    # unit's due time cannot keep it live.
    h.now = start + 121
    refused = h.apply(holder, {"kind": "heartbeat"})
    assert _suspected(refused, holder), refused


def test_a_handoff_gives_the_new_owner_the_handed_units_window(h):
    old, new = h.register("old"), h.register("new")
    start = h.now
    claims = h.acquire(old)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff"))["agreement"]
    h.ack(old, proposal)
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    h.now = start + 100
    transferred = h.apply(old, _handoff(old, new, claims))
    assert transferred["status"] == "ok", transferred
    # The window counts from the new owner's own last call, its acknowledgement,
    # and is still open 200 seconds after the handoff.
    assert {claim["checkpoint_due"] for claim in transferred["claims"]} == {start + WINDOW}
    h.now = start + WINDOW
    checkpoint = h.checkpoint(new, name="taken-over")
    assert checkpoint["status"] == "ok", checkpoint


@pytest.mark.parametrize(("handoff_at", "own_unit"), [(100.0, False), (120.0, False), (WINDOW, True)])
def test_a_handed_window_counts_from_the_new_owners_own_last_call(h, handoff_at, own_unit):
    # A handoff used to arm the new owner's window from the handoff itself, so a
    # new owner that went silent after acknowledging kept the allowance until
    # 401, 421 or, with a released unit of its own, 601 seconds after that call.
    allowance, own = _allowance(UNKNOWN_REVIEWER), resource("own.py")
    old, new = h.register("old", scope=[allowance]), h.register("new", scope=[allowance, own])
    peer = h.register("peer", scope=[allowance])
    start = h.now
    if own_unit:
        assert h.acquire(new, own)["status"] == "ok"
        assert h.checkpoint(new, name="own")["status"] == "ok"
        assert _release(h, new)["status"] == "ok"
    claims = h.acquire(old, allowance)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff",
                                       resources=[{**allowance, "owner": new["participant_id"]}]))["agreement"]
    h.ack(old, proposal)
    assert h.checkpoint(old)["status"] == "ok"
    # The new owner's acknowledgement is its last call.
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    for at in sorted({100.0, handoff_at, 200.0, WINDOW}):
        h.now = start + at
        assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
        if at == handoff_at:
            transferred = h.apply(old, _handoff(old, new, claims))
            assert transferred["status"] == "ok", transferred
    assert h.acquire(peer, allowance)["error"] == "claim_conflict"
    h.now = start + WINDOW + 1
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    taken = h.acquire(peer, allowance)
    assert taken["status"] == "ok", taken


@pytest.mark.parametrize("handoff_at", [100.0, 200.0])
def test_a_shorter_handed_interval_keeps_the_new_owners_own_window(h, handoff_at):
    # The handed window used to replace the new owner's own: with its own unit
    # released at 0 and a 60 second agreement interval, a handoff at 200 left it
    # suspect a second later, and one at 100 cut its deadline to 120.
    own, file = resource("own.py"), resource("file.py")
    old, new = h.register("old", scope=[file]), h.register("new", scope=[file, own])
    start = h.now
    assert h.acquire(new, own)["status"] == "ok"
    assert h.checkpoint(new, name="own")["status"] == "ok"
    assert _release(h, new)["status"] == "ok"
    claims = h.acquire(old, file)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff",
                                       resources=[{**file, "owner": new["participant_id"]}],
                                       checkpoint={"trigger": "unit done", "max_interval_seconds": 60}))["agreement"]
    h.ack(old, proposal)
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    h.now = start + handoff_at
    transferred = h.apply(old, _handoff(old, new, claims))
    assert transferred["status"] == "ok", transferred
    assert {claim["checkpoint_due"] for claim in transferred["claims"]} == {start + 60}
    h.now = start + 250
    taken = h.checkpoint(new, name="taken-over")
    assert taken["status"] == "ok", taken


def test_a_handoff_commit_waits_for_a_quarantined_holders_window(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder = h.register("holder", scope=[allowance])
    old, new = h.register("old", scope=[allowance]), h.register("new", scope=[allowance])
    start = h.now
    assert h.acquire(holder, allowance)["status"] == "ok"
    # Quarantined at once by its cancel, yet still inside the window it declared.
    assert h.apply(holder, {"kind": "cancel", "reason": "stop this round"})["cancel_pending"] is True
    assert h.checkpoint(old, name="cp")["status"] == "ok"
    proposal = h.apply(old, h.proposal([old, new], owner=old, pattern="handoff",
                                       resources=[{**allowance, "owner": old["participant_id"]}]))["agreement"]
    h.ack(old, proposal)
    for at in (100.0, 200.0, WINDOW, WINDOW + 1):
        h.now = start + at
        for live in (old, new):
            assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
        acknowledged = h.ack(new, proposal, accepted_checkpoint="cp")
        if at <= WINDOW:
            assert acknowledged["error"] == "claim_conflict", acknowledged
    assert acknowledged["agreement"]["state"] == "committed", acknowledged


def test_a_commit_waits_for_a_quiet_competing_owners_window(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    owner, peer = h.register("owner", scope=[allowance]), h.register("peer", scope=[allowance])
    fresh_a, fresh_b = h.register("fresh-a", scope=[allowance]), h.register("fresh-b", scope=[allowance])
    start = h.now
    held = h.apply(owner, h.proposal([owner, peer], resources=[{**allowance, "owner": owner["participant_id"]}]))
    h.ack(owner, held["agreement"])
    assert h.ack(peer, held["agreement"])["agreement"]["state"] == "committed"
    # The owner works through its agreement, releases early and goes quiet.
    assert h.acquire(owner, allowance, agreement_id="agreement")["status"] == "ok"
    assert h.checkpoint(owner)["status"] == "ok"
    assert _release(h, owner)["status"] == "ok"
    proposal = h.apply(fresh_a, h.proposal([fresh_a, fresh_b], name="fresh",
                                           resources=[{**allowance, "owner": fresh_a["participant_id"]}]))["agreement"]
    h.ack(fresh_a, proposal)
    for at in (100.0, 200.0, WINDOW, WINDOW + 1):
        h.now = start + at
        for live in (fresh_a, fresh_b):
            assert h.apply(live, {"kind": "heartbeat"})["status"] == "ok"
        acknowledged = h.ack(fresh_b, proposal)
        if at <= WINDOW:
            assert (acknowledged["error"], acknowledged["message"]) == (
                "claim_conflict", "Competing committed agreement"), acknowledged
    assert acknowledged["agreement"]["state"] == "committed", acknowledged


def test_a_window_from_an_earlier_generation_is_ignored(h):
    # An older coordinator recovers a participant without deleting its window
    # row, so after an upgrade that row must not keep the next generation live.
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    with h.service.store.transaction() as db:
        db.execute("DELETE FROM claims WHERE participant_id=?", (holder["participant_id"],))
        body = json.loads(db.execute("SELECT body FROM participants WHERE id=?", (holder["participant_id"],)).fetchone()[0])
        body.update(generation=2, running=False)
        db.execute("UPDATE participants SET body=? WHERE id=?", (canonical(body), holder["participant_id"]))
    h.now = start + 121
    assert _participant(h, holder)["status"] == "suspect"


@pytest.mark.parametrize("table", [True, False], ids=["with-window-table", "journal-before-the-table"])
def test_owner_cleanup_removes_the_window(h, table):
    a = h.register("a")
    claims = h.acquire(a)["claims"]
    h.service.close()
    if not table:
        with sqlite3.connect(h.service.store.path) as db:
            db.execute("DROP TABLE participant_windows")
    args = dict(repository_id=h.identity.repository_id, participant_id=a["participant_id"], expected_generation=1,
                claims=[{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims], execution_pid=999999,
                checkpoint_id=None, inspection="inspected dirty checkout", reason="lost capability", owner_authorized=True,
                stopped_probe=lambda pid: True)
    assert cleanup(h.directory, **args)["released"] == [claims[0]["claim_id"]]
    with h.service.store.transaction(write=False) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert ("participant_windows" in names) is table
        if table:
            assert db.execute("SELECT COUNT(*) FROM participant_windows").fetchone()[0] == 0
    h.service.start()


def test_a_shorter_next_unit_replaces_the_window(h):
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    assert h.checkpoint(holder)["status"] == "ok"
    assert _release(h, holder)["status"] == "ok"
    h.now = start + 10
    short = h.acquire(holder, resource("next.py"), checkpoint={"trigger": "short unit", "max_interval_seconds": 60})
    assert short["status"] == "ok", short
    # The new unit's window and the deadline after its acquire count, not the
    # longer window of the unit released before it.
    h.now = start + 10 + 121
    assert _suspected(h.apply(holder, {"kind": "heartbeat"}), holder)


def test_a_late_checkpoint_does_not_renew_the_window(h):
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    h.now = start + 299
    assert h.checkpoint(holder, release_ready=False)["status"] == "ok"
    # Past the unit's checkpoint_due only the deadline after that checkpoint counts.
    h.now = start + 299 + 120
    assert _participant(h, holder)["status"] == "active"
    h.now += 1
    assert _participant(h, holder)["status"] == "suspect"


def test_an_assigned_allowance_of_a_quiet_owner_excludes_until_its_window_closes(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    owner, peer = h.register("owner", scope=[allowance]), h.register("peer", scope=[allowance])
    taker = h.register("taker", scope=[allowance])
    start = h.now
    agreement = h.apply(owner, h.proposal([owner, peer], resources=[{**allowance, "owner": owner["participant_id"]}]))
    h.ack(owner, agreement["agreement"])
    assert h.ack(peer, agreement["agreement"])["agreement"]["state"] == "committed"
    # The owner works through the agreement, releases early and goes quiet: only
    # the assignment, not a claim, can exclude the taker now.
    assert h.acquire(owner, allowance, agreement_id="agreement")["status"] == "ok"
    assert h.checkpoint(owner)["status"] == "ok"
    assert _release(h, owner)["status"] == "ok"
    for at in (100.0, 200.0, WINDOW):
        h.now = start + at
        assert h.apply(taker, {"kind": "heartbeat"})["status"] == "ok"
        refused = h.acquire(taker, allowance)
        assert (refused["error"], refused["message"]) == ("claim_conflict", "Resource assigned by a committed agreement"), refused
    h.now = start + WINDOW + 1
    assert h.apply(taker, {"kind": "heartbeat"})["status"] == "ok"
    assert h.acquire(taker, allowance)["status"] == "ok"


def test_the_window_stays_out_of_the_projected_participant_body(h):
    # Snapshots return stored participant bodies through a closed schema that
    # clients cache when they list the tools and that older coordinators
    # enforce on the same journal, so every stored key must stay a field of it.
    old, new = h.register("old"), h.register("new")
    claims = h.acquire(old)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff"))["agreement"]
    h.ack(old, proposal)
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    assert h.apply(old, _handoff(old, new, claims))["status"] == "ok"
    assert h.checkpoint(new, name="taken-over")["status"] == "ok"
    assert _release(h, new)["status"] == "ok"
    with h.service.store.transaction(write=False) as db:
        stored = [json.loads(row[0]) for row in db.execute("SELECT body FROM participants")]
        windows = dict(db.execute("SELECT participant_id, checkpoint_due FROM participant_windows").fetchall())
    assert all(set(body) <= set(Participant.model_fields) for body in stored)
    assert set(windows) == {old["participant_id"], new["participant_id"]}


def test_a_journal_from_before_the_window_table_gains_it_on_start(h):
    holder = h.register("holder")
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("DROP TABLE participant_windows")
    h.service.start()
    with h.service.store.transaction(write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
    assert h.recover(holder)["status"] == "ok"
    assert h.acquire(holder)["status"] == "ok"
    h.now += 200
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"


def _handoff(old, new, claims, agreement="agreement"):
    return {"kind": "handoff", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims],
            "old_owner": old["participant_id"], "new_owner": new["participant_id"],
            "old_generation": old["generation"], "new_generation": new["generation"],
            "checkpoint_id": "cp", "agreement_id": agreement}


def _suspected(refused, actor, reason="heartbeat_overdue"):
    """A stale_generation that names the participant and, in its message, why it was suspected."""
    return ((refused.get("error"), refused.get("participant_id")) == ("stale_generation", actor["participant_id"])
            and f"({reason})" in refused.get("message", ""))


# A participant that released its unit and then waited, for its user or for a
# peer, used to be refused with stale_generation once its heartbeat lapsed,
# although it held nothing that a lapse could leave unreconciled; recovering
# cost a read, a recover and the acquire again, once per work unit (#620).
def _idle_after_a_unit(h, task="idle", **register):
    """A participant that acquired, checkpointed release-ready and released, and the time its window closed."""
    actor = h.register(task, **register)
    due = h.acquire(actor)["claims"][0]["checkpoint_due"]
    assert h.checkpoint(actor)["status"] == "ok"
    assert _release(h, actor)["status"] == "ok"
    return actor, due


def _suspected_by_a_peer_read(h, actor, due):
    h.now = due + 1
    h.read()
    suspect = _participant(h, actor)
    assert (suspect["status"], suspect["reason"]) == ("suspect", "heartbeat_overdue")


def test_an_idle_participant_acquires_again_after_a_lapse_without_recover(h):
    idle, due = _idle_after_a_unit(h)
    generation = idle["generation"]
    _suspected_by_a_peer_read(h, idle, due)
    acquired = h.acquire(idle, resource("next.py"))
    assert acquired["status"] == "ok", acquired
    # Accepted on the generation that lapsed; like a recovery, the revival
    # starts a new one, which the response and the event carry.
    assert acquired["generation"] == acquired["event"]["generation"] == generation + 1
    assert acquired["claims"][0]["generation"] == generation + 1
    revived = _participant(h, idle)
    assert (revived["status"], revived["reason"]) == ("active", None)
    assert not [event for event in h.read()["events"] if event["kind"] == "recover"]


def test_an_idle_participants_own_call_after_a_lapse_keeps_the_revision_it_read(h):
    idle, due = _idle_after_a_unit(h)
    revision = h.read()["revision"]
    # Nobody else called in between, so the lapse is still unrecorded: the
    # call's own reconciliation must not move the revision it expects.
    h.now = due + 3600
    # Built by hand: the harness reads (and so reconciles) before every request.
    request = parse_apply({"protocol": PROTOCOL, "repository_id": h.identity.repository_id,
                           "participant_id": idle["participant_id"], "capability": idle["capability"],
                           "operation_id": str(uuid.uuid4()), "expected_revision": revision,
                           "expected_generation": idle["generation"],
                           "action": {"kind": "acquire", "resources": [resource("next.py")], "work_unit_id": "next",
                                      "checkpoint": {"trigger": "unit done"}}})
    acquired = h.service.apply(request, h.identity)
    assert acquired["status"] == "ok", acquired
    assert acquired["revision"] == revision + 1
    assert not [event for event in h.read()["events"]
                if event["kind"] == "reconcile" and event["subject_id"] == idle["participant_id"]]


@pytest.mark.parametrize("action", [{"kind": "heartbeat"}, {"kind": "cancel", "reason": "task ended"}])
def test_an_idle_participants_next_action_of_any_kind_revives_it(h, action):
    idle, due = _idle_after_a_unit(h)
    _suspected_by_a_peer_read(h, idle, due)
    result = h.apply(idle, action)
    assert result["status"] == "ok", result


def test_a_revived_participant_is_suspected_again_after_the_next_silence(h):
    idle, due = _idle_after_a_unit(h)
    _suspected_by_a_peer_read(h, idle, due)
    assert h.apply(idle, {"kind": "heartbeat"})["status"] == "ok"
    h.now += 121
    h.read()
    assert _participant(h, idle)["status"] == "suspect"
    # Still idle, so the next call revives it again.
    assert h.apply(idle, {"kind": "heartbeat"})["status"] == "ok"


def _recover_from_checkpoint(h, actor):
    """The harness's recover, naming the latest checkpoint the participant recorded."""
    latest = _participant(h, actor)["checkpoint"]["checkpoint_id"]
    return h.recover(actor, reconciliation={"checkpoint_id": latest, "inspected": True, "summary": "inspected"})


def _with_a_later_checkpoint_not_release_ready(h, actor):
    assert h.checkpoint(actor, name="cp-2", release_ready=False)["status"] == "ok"


def _with_declared_intent(h, actor):
    declared = h.apply(actor, {"kind": "declare_intent", "resources": [resource("next.py")], "checkpoint": {"trigger": "unit done"}})
    assert declared["status"] == "ok", declared


def _named_in_a_proposal(h, actor):
    peer = h.register("peer")
    assert h.apply(peer, h.proposal([peer, actor], owner=peer))["status"] == "ok"


def _party_to_a_committed_agreement(h, actor):
    """Committed now; a lapse suspends it at the next reconciliation, a read before the call or the call's own."""
    peer = h.register("peer")
    proposal = h.apply(peer, h.proposal([peer, actor], owner=peer))["agreement"]
    h.ack(peer, proposal)
    assert h.ack(actor, proposal)["agreement"]["state"] == "committed"


@pytest.mark.parametrize("condition", [_with_a_later_checkpoint_not_release_ready, _with_declared_intent, _named_in_a_proposal,
                                       _party_to_a_committed_agreement])
def test_a_participant_that_is_not_idle_still_needs_recover(h, condition):
    idle, due = _idle_after_a_unit(h)
    condition(h, idle)
    h.now = max(due, h.now) + 121
    h.read()
    refused = h.acquire(idle, resource("next.py"))
    assert _suspected(refused, idle), refused
    assert _recover_from_checkpoint(h, idle)["status"] == "ok"


def test_a_lapsed_holder_still_needs_recover(h):
    holder = h.register("holder")
    due = h.acquire(holder)["claims"][0]["checkpoint_due"]
    assert h.checkpoint(holder)["status"] == "ok"
    h.now = due + 1
    refused = h.apply(holder, {"kind": "heartbeat"})
    assert _suspected(refused, holder), refused


def test_registration_guidance_states_the_claim_holders_order(h):
    """Registration tells a participant how to hold a claim without lapsing in it (#539).

    Its liveness follows its own calls, which stop while one tool runs or while
    it waits for workers, so the order is stated where every participant meets
    it. The behaviour it describes is tested above: a participant that released
    its unit is revived by its next action
    (``test_an_idle_participant_acquires_again_after_a_lapse_without_recover``),
    and one that lapsed with claims held needs recover
    (``test_a_lapsed_holder_still_needs_recover``); which calls keep an
    allowance holder live past its window is tested in
    ``tests/test_cooperation_mailbox.py``
    (``test_only_a_refreshing_call_keeps_an_allowance_holder_past_its_window``).
    """
    registered = h.register("guided")
    assert registered["guidance"] == REGISTER_GUIDANCE
    RegisterSuccess.model_validate({key: registered[key] for key in RegisterSuccess.model_fields})
    text = " ".join(REGISTER_GUIDANCE.split()).lower()
    # Whole clauses, so that dropping any stated step fails here.
    for clause in ("claims reserve metadata only; check ownership before each bounded work unit.",
                   "for a claim on files or an integration target, hold it only for the write: compose, test and "
                   "wait for workers, reviews or builds outside it.",
                   "send acquire alone and write only after it returns ok;",
                   "once it returns ok, re-read what you will write,",
                   "finish the write and record a checkpoint with release_ready true before the checkpoint_due that "
                   "acquire returns, then release;",
                   "release rather than hold such a claim across any longer wait.",
                   "an external_quota claim instead stays held until the reviewer's round it pays for has settled or "
                   "its pause is published; a heartbeat's checkpoint_required does not end that hold.",
                   "past its checkpoint_due a holder stays live only while its last refreshing call is under 120 "
                   "seconds old:",
                   "make one within the 120 seconds before checkpoint_due, then at least every 120 seconds,",
                   "and run no tool and no wait that would delay the next one.",
                   "a refreshing call is an accepted cooperation_apply action for yourself, such as heartbeat, or one "
                   "you relay for a child, or an accepted cooperation_send, cooperation_ack or cooperation_request_update; cooperation_read, "
                   "cooperation_receive, cooperation_request_status and cooperation_wait refresh nothing.",
                   "a cooperation_apply retry under the same operation_id, answered from its stored receipt, "
                   "refreshes nothing, while a retried send, ack or request update does:",
                   "after a lost heartbeat response, retry it under the same operation_id; once that answers ok, "
                   "count the 120 seconds from when you first sent it, until then from your refreshing call before "
                   "it, and make a fresh heartbeat with a new operation_id before they run out.",
                   "if that ok comes only after those 120 seconds have run out, it proves nothing: you may already "
                   "be suspected and another session may hold what you claimed, so use nothing under the claim, "
                   "read a snapshot, and if it shows you suspected, recover, then acquire again.",
                   "keep a generation for each participant you act for, since a revival or a recover starts a new "
                   "generation,",
                   "take it only from a response about that participant: an ok response or a stale_generation "
                   "without a participant_id carries its subject's, the child's for a relayed call, and a "
                   "stale_generation naming a participant_id carries that participant's.",
                   "take the revision from the latest response that carries one; when a response lacks a value you "
                   "need, read a snapshot before you retry.",
                   "your next action revives a lapse only when you hold nothing and your last checkpoint is "
                   "release-ready;",
                   "otherwise recover, then acquire again, before any further write."):
        assert clause in text, clause
    for phrase in ("keep capability private", "agents-core://cooperation/schema", "never infer consent from expiry"):
        assert phrase in text, phrase


def test_a_participant_that_never_finished_a_unit_still_needs_recover(h):
    fresh = h.register("fresh")
    h.now += 121
    h.read()
    assert _suspected(h.apply(fresh, {"kind": "heartbeat"}), fresh)


def test_an_idle_participant_suspected_by_a_restart_still_needs_recover(h):
    idle, due = _idle_after_a_unit(h)
    h.service.close()
    h.service.start()
    # Past the unit's window, which outlasts the reconnection window here.
    h.now = due + 1
    refused = h.acquire(idle, resource("next.py"))
    assert _suspected(refused, idle, "coordinator_restart"), refused
    assert _recover_from_checkpoint(h, idle)["status"] == "ok"


def test_an_idle_participant_suspected_for_another_reason_still_needs_recover(h):
    idle, _ = _idle_after_a_unit(h)
    # A cycle among declared dependencies is not a pause: set it directly,
    # as reconciliation would, on a participant that is otherwise idle.
    with h.service.store.transaction() as db:
        participant = h.service._participant(db, h.identity.repository_id, idle["participant_id"])
        h.service._suspect(db, participant, "dependency_cycle")
    refused = h.apply(idle, {"kind": "heartbeat"})
    assert _suspected(refused, idle, "dependency_cycle"), refused


def test_a_relayed_action_does_not_revive_an_idle_child(h):
    parent = h.register("parent")
    child, due = _idle_after_a_unit(h, "child", parent=parent)
    # The parent keeps itself live; the child's own model never acts again.
    while h.now < due + 1:
        h.now = min(h.now + 60, due + 1)
        assert h.apply(parent, {"kind": "heartbeat"})["status"] == "ok"
    assert _participant(h, child)["status"] == "suspect"
    refused = h.apply(parent, {"kind": "heartbeat"}, subject_id=child["participant_id"], expected_generation=child["generation"])
    assert _suspected(refused, child), refused


def test_a_second_release_recovery_names_the_evidence_kind_left(h):
    idle, due = _idle_after_a_unit(h)
    h.now = due + 1
    released = {"kind": "released", "reference": "release event", "execution_id": "execution-1"}
    reconciliation = {"checkpoint_id": "cp", "inspected": True, "summary": "released unit inspected"}
    assert h.recover(idle, execution_evidence=released, reconciliation=reconciliation)["status"] == "ok"
    again = h.recover(idle, execution_evidence=released, reconciliation={**reconciliation, "checkpoint_id": None})
    assert again["error"] == "scope_denied"
    # The remedy comes with its precondition: stopped is an attestation.
    assert "execution has stopped and its state is inspected" in again["message"]
    assert "kind stopped" in again["message"]
    assert h.recover(idle)["status"] == "ok"


def _apply_at_revision(h, actor, action, revision):
    """An apply built by hand: the harness reads (and so reconciles) before every request."""
    request = parse_apply({"protocol": PROTOCOL, "repository_id": h.identity.repository_id,
                           "participant_id": actor["participant_id"], "capability": actor["capability"],
                           "operation_id": str(uuid.uuid4()), "expected_revision": revision,
                           "expected_generation": actor["generation"], "action": action})
    return h.service.apply(request, h.identity)


@pytest.mark.parametrize("ending", ["cancelled", "rejected", "expired"])
def test_a_participant_whose_agreement_ended_is_revived(h, ending):
    idle, _ = _idle_after_a_unit(h)
    peer = h.register("peer")
    proposal = h.apply(peer, h.proposal([peer, idle], owner=peer))["agreement"]
    if ending == "cancelled":
        assert h.apply(peer, {"kind": "cancel", "agreement_id": "agreement", "reason": "not needed"})["status"] == "ok"
    elif ending == "rejected":
        assert h.apply(peer, {"kind": "reject", "agreement_id": "agreement", "reason": "not needed",
                              "proposal_revision": proposal["proposal_revision"]})["status"] == "ok"
    h.now = proposal["deadline"] + 1
    assert _agreement_state(h) == ending
    acquired = h.acquire(idle, resource("next.py"))
    assert acquired["status"] == "ok", acquired


def test_a_committed_agreement_at_the_call_keeps_its_party_from_reviving(h):
    idle, due = _idle_after_a_unit(h)
    _party_to_a_committed_agreement(h, idle)
    revision = h.read()["revision"]
    # Nobody reads in between, so the agreement is still committed when the
    # participant's own call looks at it.
    h.now = due + 3600
    refused = _apply_at_revision(h, idle, {"kind": "heartbeat"}, revision)
    assert _suspected(refused, idle), refused


def test_a_proposal_past_its_deadline_no_longer_keeps_a_party_from_reviving(h):
    idle, _ = _idle_after_a_unit(h)
    peer = h.register("peer")
    proposal = h.apply(peer, h.proposal([peer, idle], owner=peer))["agreement"]
    revision = h.read()["revision"]
    h.now = proposal["deadline"] + 1
    # Unrecorded until this call: the participant is revived, and the expiry
    # the same call records moves the revision, so it reads and retries
    # instead of recovering.
    moved = _apply_at_revision(h, idle, {"kind": "heartbeat"}, revision)
    assert moved["error"] == "stale_revision", moved
    assert _agreement_state(h) == "expired"
    assert h.apply(idle, {"kind": "heartbeat"})["status"] == "ok"


def test_a_proposal_that_revives_its_proposer_binds_it_at_the_new_generation(h):
    idle, due = _idle_after_a_unit(h)
    generation = idle["generation"]
    _suspected_by_a_peer_read(h, idle, due)
    peer = h.register("peer")
    # A first proposal names its proposer in no open agreement yet, so it
    # revives it; the request binds the proposer at the generation it read.
    proposed = h.apply(idle, h.proposal([idle, peer], owner=idle))
    assert proposed["status"] == "ok", proposed
    assert proposed["generation"] == proposed["event"]["generation"] == generation + 1
    # The stored and the returned binding agree with that generation, not the
    # one that lapsed under the call.
    stored = [a for a in h.read()["agreements"] if a["agreement_id"] == "agreement"][0]
    assert _bindings(proposed["agreement"])[idle["participant_id"]] == generation + 1
    assert _bindings(stored)[idle["participant_id"]] == generation + 1
    assert h.ack(idle, proposed["agreement"])["status"] == "ok"
    committed = h.ack(peer, proposed["agreement"])
    assert committed["agreement"]["state"] == "committed", committed
    assert _bindings(committed["agreement"]) == {idle["participant_id"]: generation + 1,
                                                 peer["participant_id"]: peer["generation"]}


def test_a_lapsed_idle_parent_is_not_revived_by_relaying_for_its_child(h):
    parent = h.register("parent")
    child = h.register("child", parent=parent)
    due = h.acquire(parent)["claims"][0]["checkpoint_due"]
    assert h.checkpoint(parent)["status"] == "ok"
    assert _release(h, parent)["status"] == "ok"
    h.now = due + 1
    # A relayed call revives nobody; the parent's own call revives it.
    refused = h.apply(parent, {"kind": "heartbeat"}, subject_id=child["participant_id"], expected_generation=child["generation"])
    assert _suspected(refused, parent), refused
    assert h.apply(parent, {"kind": "heartbeat"})["status"] == "ok"


def _agreement_state(h, name="agreement"):
    return [a for a in h.read()["agreements"] if a["agreement_id"] == name][0]["state"]


def test_a_second_execution_on_the_same_capability_is_refused_after_a_revival(h):
    idle, due = _idle_after_a_unit(h)
    twin = dict(idle)  # a resumed or forked session still holding the old generation
    h.now = due + 1
    assert h.acquire(idle, resource("next.py"))["status"] == "ok"
    refused = h.apply(twin, {"kind": "heartbeat"})
    assert refused["error"] == "stale_generation", refused
    assert refused["generation"] == idle["generation"] == twin["generation"] + 1


def test_a_recover_after_an_idle_lapse_advances_the_generation_once(h):
    idle, due = _idle_after_a_unit(h)
    generation = idle["generation"]
    h.now = due + 1
    released = {"kind": "released", "reference": "release event", "execution_id": "execution-1"}
    reconciliation = {"checkpoint_id": "cp", "inspected": True, "summary": "released unit inspected"}
    recovered = h.recover(idle, execution_evidence=released, reconciliation=reconciliation)
    assert recovered["status"] == "ok", recovered
    assert recovered["generation"] == generation + 1


def test_a_holder_citing_release_evidence_gets_no_stopped_hint(h):
    holder = h.register("holder")
    assert h.acquire(holder)["status"] == "ok"
    released = {"kind": "released", "reference": "release event", "execution_id": "execution-1"}
    refused = h.recover(holder, execution_evidence=released)
    assert refused["error"] == "scope_denied", refused
    # Recover would release the listed claims: no hint toward an attestation.
    assert "kind stopped" not in refused["message"]


def test_a_relayed_recover_citing_release_evidence_gets_no_stopped_hint(h):
    parent = h.register("parent")
    child = h.register("child", parent=parent)
    released = {"kind": "released", "reference": "release event", "execution_id": "execution-1"}
    refused = h.recover(parent, subject=child, execution_evidence=released)
    assert refused["error"] == "scope_denied", refused
    assert "kind stopped" not in refused["message"]



# A revision checked against the caller's own events, not the whole journal (#797).

def _unit(name="unit"):
    return {"kind": "acquire", "resources": [resource()], "work_unit_id": name, "checkpoint": {"trigger": "unit done"}}


def test_an_unrelated_write_and_a_registration_leave_an_acquire_current(h):
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.read()["revision"]
    assert h.acquire(peer, resource("other.py"))["status"] == "ok"
    h.register("late")  # moves the revision without an event
    acquired = h.apply(holder, _unit(), expected_revision=seen)
    assert acquired["status"] == "ok", acquired
    assert acquired["revision"] == h.read()["revision"] > seen + 1


@pytest.mark.parametrize("kind", ["paused", "consumed"])
def test_an_observation_of_an_allowance_keeps_an_older_revision_stale_for_its_acquire(h, kind):
    """No claim shows a pause that somebody saw without holding the allowance, or a review that ran by itself, so an
    acquire prepared before it was published would ask the reviewer inside the pause. Another allowance is no concern."""
    rabbit, other = _allowance("coderabbitai[bot]"), _allowance(UNKNOWN_REVIEWER)
    asking, observer = h.register("asking", scope=[rabbit, other]), h.register("observer", scope=[rabbit])
    observation = _pause(h, "coderabbitai[bot]") if kind == "paused" else quota.consumed_observation(
        rabbit["resource_key"], "CodeRabbit reviewed the push automatically.", observed_at=h.now)
    seen = h.read()["revision"]
    assert h.checkpoint(observer, external_quota=[observation])["status"] == "ok"
    wants = {**_unit(), "resources": [rabbit]}
    refused = h.apply(asking, wants, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused
    assert h.apply(asking, {**wants, "resources": [other]}, expected_revision=seen)["status"] == "ok"


def test_a_stale_acquire_still_meets_a_peers_claim_on_the_same_file(h):
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.read()["revision"]
    assert h.acquire(peer)["status"] == "ok"
    refused = h.apply(holder, _unit(), expected_revision=seen)
    assert refused["error"] == "claim_conflict", refused


@pytest.mark.parametrize("kind", ["heartbeat", "checkpoint", "release"])
def test_an_unrelated_write_leaves_the_holders_own_unit_actions_current(h, kind):
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.acquire(holder)["revision"]
    if kind == "release":  # a release needs a release-ready checkpoint first
        seen = h.checkpoint(holder)["revision"]
    assert h.acquire(peer, resource("other.py"))["status"] == "ok"
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    claims = [{"claim_id": c["claim_id"], "expected_revision": c["revision"]}
              for c in h.read()["claims"] if c["participant_id"] == holder["participant_id"]]
    action = {"heartbeat": {"kind": "heartbeat"},
              "checkpoint": {"kind": "checkpoint", "checkpoint_id": "cp", "release_ready": True},
              "release": {"kind": "release", "reason": "unit done", "claims": claims}}[kind]
    result = h.apply(holder, action, expected_revision=seen)
    assert result["status"] == "ok", result


def test_the_callers_own_later_event_keeps_its_older_revision_stale(h):
    holder = h.register("holder")
    seen = h.read()["revision"]
    assert h.acquire(holder)["status"] == "ok"
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused
    assert refused["revision"] == h.read()["revision"]


def test_a_relayed_write_about_the_caller_keeps_its_older_revision_stale(h):
    parent = h.register("parent")
    child = h.register("child", parent=parent, scope=[resource()], communication_mode="parent_relay")
    seen = h.read()["revision"]
    relay = {"subject_id": child["participant_id"], "expected_generation": child["generation"]}
    assert h.apply(parent, {"kind": "heartbeat"}, **relay)["status"] == "ok"
    refused = h.apply(parent, {"kind": "heartbeat"}, **relay, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_a_peer_agreement_naming_the_caller_keeps_its_older_revision_stale(h):
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.read()["revision"]
    assert h.apply(peer, h.proposal([peer, holder], owner=peer))["status"] == "ok"
    refused = h.apply(holder, _unit(), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_a_write_by_an_agreement_partner_keeps_an_older_revision_stale(h):
    holder, peer, other = h.register("holder"), h.register("peer"), h.register("other")
    assert h.apply(peer, h.proposal([peer, holder], owner=peer))["status"] == "ok"
    seen = h.read()["revision"]
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)["status"] == "ok"
    seen = h.read()["revision"]
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_an_agreement_action_still_needs_the_current_revision(h):
    holder, peer, other = h.register("holder"), h.register("peer"), h.register("other")
    seen = h.read()["revision"]
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    refused = h.apply(holder, h.proposal([holder, peer]), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_a_revision_ahead_of_the_journal_is_refused(h):
    holder = h.register("holder")
    ahead = h.read()["revision"] + 1
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=ahead)
    assert refused["error"] == "stale_revision", refused
    assert refused["revision"] == ahead - 1
    assert refused["message"] == STALE_REVISION_RETRY


def test_a_stale_revision_refusal_says_how_to_retry(h):
    """#797, option 4: the refusal states the retry contract and names no revision number to resend."""
    holder, other = h.register("holder"), h.register("other")
    seen = h.read()["revision"]
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    refused = h.apply(holder, h.proposal([holder, other]), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused
    current = h.read()["revision"]
    assert refused["revision"] == current
    for phrase in ("Nothing was written and no receipt was stored.",
                   "Read again, check the action against what the read returns, and resend it with that read's revision",
                   "the same operation_id may be reused",
                   "Do not resend the revision field of this refusal",
                   "A refused call refreshes no liveness"):
        assert phrase in refused["message"], refused["message"]
    # The refusal hands out no number to resend: neither the one it refused nor its own.
    assert str(seen) not in refused["message"] and str(current) not in refused["message"]


def test_a_refused_call_is_retried_once_under_its_own_operation_id(h):
    """A refusal stores no receipt, so its operation_id carries the retry, and the retry commits once (#797)."""
    holder, other = h.register("holder"), h.register("other")
    action, operation = h.proposal([holder, other]), str(uuid.uuid4())
    seen = h.read()["revision"]
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    refused = h.apply(holder, action, expected_revision=seen, operation_id=operation)
    assert refused["error"] == "stale_revision", refused
    # The contract's path: read again, then resend with the read's revision.
    retry = h.request(holder, action, expected_revision=h.read()["revision"], operation_id=operation)
    accepted = h.service.apply(retry, h.identity)
    assert accepted["status"] == "ok", accepted
    revision = h.read()["revision"]
    # The same request again answers from the receipt the retry stored and writes nothing.
    assert h.service.apply(retry, h.identity) == accepted
    assert h.read()["revision"] == revision


def test_a_refused_call_refreshes_no_liveness(h):
    """#797: only an accepted action moves last_seen, so retrying refused calls keeps no claim holder live."""
    holder, other = h.register("holder"), h.register("other")
    seen = h.read()["revision"]
    before = _participant(h, holder)["last_seen"]
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    h.now += 60
    refused = h.apply(holder, h.proposal([holder, other]), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused
    assert _participant(h, holder)["last_seen"] == before


def test_a_refusal_rolls_back_its_own_reconciliation(h):
    """#797: a refusal's revision can count reconciliation the refused call rolled back; the read's is the one to resend."""
    peer = h.register("peer")
    assert h.acquire(peer, resource("peer.py"), checkpoint={"trigger": "unit done", "max_interval_seconds": 1})["status"] == "ok"
    h.now += 100
    caller = h.register("caller")
    seen = h.read()["revision"]
    # 125 seconds after its last call and past its unit's window, the peer lapses; nobody
    # reads, so the lapse is still unrecorded, while the caller registered 25 seconds ago.
    h.now += 25

    def journal():
        with h.service.store.transaction(write=False) as db:
            return (db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                    db.execute("SELECT revision FROM repositories WHERE id=?", (h.identity.repository_id,)).fetchone()[0])

    before = journal()
    operation = str(uuid.uuid4())

    def declare(revision):
        # Built by hand: the harness reads, and so reconciles, before every request.
        return parse_apply({"protocol": PROTOCOL, "repository_id": h.identity.repository_id,
                            "participant_id": caller["participant_id"], "capability": caller["capability"],
                            "operation_id": operation, "expected_revision": revision,
                            "expected_generation": caller["generation"],
                            "action": {"kind": "declare_intent", "resources": [resource("next.py")],
                                       "checkpoint": {"trigger": "unit done"}}})

    refused = h.service.apply(declare(seen), h.identity)
    assert refused["error"] == "stale_revision", refused
    # The refusal counted the peer's reconciliation, then rolled it back with everything else.
    assert refused["revision"] > before[1], refused
    assert journal() == before
    accepted = h.service.apply(declare(h.read()["revision"]), h.identity)
    assert accepted["status"] == "ok", accepted


def test_a_revision_older_than_the_checked_window_is_stale(h, monkeypatch):
    from src.cooperation import service
    monkeypatch.setattr(service, "STALE_REVISION_WINDOW", 2)
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.read()["revision"]
    for _ in range(2):
        assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)["status"] == "ok"
    seen = h.read()["revision"]
    for _ in range(3):
        assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_collected_events_after_the_revision_keep_it_stale(h):
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.read()["revision"]
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(peer, {"kind": "heartbeat"})["status"] == "ok"
    with h.service.store.transaction() as db:
        # What collect_terminal leaves behind: a prefix of the events is gone,
        # so the journal can no longer show what happened after ``seen``.
        first = db.execute("SELECT MIN(cursor) FROM events").fetchone()[0]
        db.execute("DELETE FROM events WHERE cursor=?", (first,))
        db.execute("UPDATE repositories SET minimum_cursor=?", (first,))
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_the_relayed_childs_own_later_call_keeps_the_parents_older_revision_stale(h):
    parent = h.register("parent")
    child = h.register("child", parent=parent, scope=[resource()])
    seen = h.read()["revision"]
    assert h.apply(child, {"kind": "heartbeat"})["status"] == "ok"
    relay = {"subject_id": child["participant_id"], "expected_generation": child["generation"]}
    refused = h.apply(parent, {"kind": "heartbeat"}, **relay, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_a_partner_suspected_by_the_coordinator_keeps_an_older_revision_stale(h):
    holder, partner = h.register("holder"), h.register("partner")
    assert h.apply(partner, h.proposal([partner, holder], owner=partner))["status"] == "ok"
    h.now += 100
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    seen = h.read()["revision"]
    h.now += 50  # the partner's last call is now 150 s old: the coordinator suspects it
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_a_peers_whole_unit_on_the_same_file_keeps_an_older_acquire_stale(h):
    holder, peer = h.register("holder"), h.register("peer")
    seen = h.read()["revision"]
    assert h.acquire(peer)["status"] == "ok"
    assert h.checkpoint(peer)["status"] == "ok"
    assert _release(h, peer)["status"] == "ok"
    refused = h.apply(holder, _unit(), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused
    # The same unit on another file leaves the revision current.
    seen = h.read()["revision"]
    assert h.acquire(peer, resource("other.py"))["status"] == "ok"
    assert h.apply(holder, _unit(), expected_revision=seen)["status"] == "ok"


def test_a_changed_artifact_a_partner_consumes_keeps_an_older_revision_stale(h):
    producer, partner, holder = h.register("producer"), h.register("partner"), h.register("holder")
    assert h.apply(partner, _intent([resource("consumer.py")], [_dependency(producer, partner)]))["status"] == "ok"
    artifact = _artifact(h, producer)
    assert h.checkpoint(producer, artifacts=[artifact])["status"] == "ok"
    assert h.apply(partner, _accept(artifact, partner))["status"] == "ok"
    assert h.acquire(partner, resource("consumer.py"))["status"] == "ok"
    assert h.apply(partner, h.proposal([partner, holder], owner=partner))["status"] == "ok"
    seen = h.read()["revision"]
    # Suspects the running partner without an event that names it or the agreement.
    assert h.checkpoint(producer, name="cp2", artifacts=[_artifact(h, producer, head="d" * 40)])["status"] == "ok"
    refused = h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)
    assert refused["error"] == "stale_revision", refused
    # An artifact that only a participant outside the holder's agreements
    # consumes leaves the revision current.
    other = h.register("other")
    assert h.apply(other, _intent([resource("other.py")], [_dependency(producer, other, "theirs")]))["status"] == "ok"
    seen = h.read()["revision"]
    assert h.checkpoint(producer, name="cp3", artifacts=[_artifact(h, producer, artifact="theirs")])["status"] == "ok"
    assert h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)["status"] == "ok"


def test_a_unit_handed_over_on_the_same_file_keeps_an_older_acquire_stale(h):
    old, new, holder = h.register("old"), h.register("new"), h.register("holder")
    claims = h.acquire(old)["claims"]
    proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff"))["agreement"]
    assert h.ack(old, proposal)["status"] == "ok"
    assert h.checkpoint(old)["status"] == "ok"
    assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    seen = h.read()["revision"]
    action = {"kind": "handoff", "claims": [{"claim_id": c["claim_id"], "expected_revision": c["revision"]} for c in claims],
              "old_owner": old["participant_id"], "new_owner": new["participant_id"], "old_generation": old["generation"],
              "new_generation": new["generation"], "checkpoint_id": "cp", "agreement_id": "agreement"}
    assert h.apply(old, action)["status"] == "ok"
    assert h.checkpoint(new, name="new-cp")["status"] == "ok"
    assert _release(h, new)["status"] == "ok"
    refused = h.apply(holder, _unit("after"), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


@pytest.mark.parametrize("key, refused", [("file.py", True), ("other.py", False)])
def test_a_relayed_peer_acquire_is_judged_by_what_it_claimed(h, key, refused):
    parent, holder = h.register("parent"), h.register("holder")
    child = h.register("child", parent=parent, scope=[resource(), resource("other.py")])
    seen = h.read()["revision"]
    relay = {"subject_id": child["participant_id"], "expected_generation": child["generation"]}
    # The receipt is stored under the relaying parent, the event's actor.
    assert h.apply(parent, {**_unit("peer"), "resources": [resource(key)]}, **relay)["status"] == "ok"
    assert h.apply(parent, {"kind": "checkpoint", "checkpoint_id": "cp", "release_ready": True}, **relay)["status"] == "ok"
    claims = [{"claim_id": c["claim_id"], "expected_revision": c["revision"]}
              for c in h.read()["claims"] if c["participant_id"] == child["participant_id"]]
    assert h.apply(parent, {"kind": "release", "reason": "unit done", "claims": claims}, **relay)["status"] == "ok"
    result = h.apply(holder, _unit(), expected_revision=seen)
    assert result.get("error", result["status"]) == ("stale_revision" if refused else "ok"), result


def test_a_peer_acquire_whose_result_retention_collected_keeps_an_older_acquire_stale(h):
    peer, holder = h.register("peer"), h.register("holder")
    seen = h.read()["revision"]
    acquired = h.acquire(peer, resource("other.py"))
    assert acquired["status"] == "ok"
    with h.service.store.transaction() as db:
        # What collect_terminal does to an old receipt: what it claimed is unknown.
        db.execute("DELETE FROM receipts WHERE participant_id=? AND operation_id=?",
                   (peer["participant_id"], acquired["event"]["operation_id"]))
    refused = h.apply(holder, _unit(), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


def test_an_artifact_another_attempt_of_a_partners_task_consumes_leaves_the_revision_current(h):
    producer, partner, holder = h.register("producer"), h.register("partner"), h.register("holder")
    assert h.apply(partner, h.proposal([partner, holder], owner=partner))["status"] == "ok"
    # Another attempt of the partner's task consumes the artifact: a changed
    # artifact suspects only that attempt, never the holder's partner.
    retry = h.register("partner", attempt_id="2")
    dependency = {**_dependency(producer, retry, "theirs"), "consumer_attempt_id": "2"}
    assert h.apply(retry, _intent([resource("other.py")], [dependency]))["status"] == "ok"
    seen = h.read()["revision"]
    assert h.checkpoint(producer, artifacts=[_artifact(h, producer, artifact="theirs")])["status"] == "ok"
    assert h.apply(holder, {"kind": "heartbeat"}, expected_revision=seen)["status"] == "ok"


def test_a_peer_acquire_whose_operation_id_a_later_call_reused_keeps_an_older_acquire_stale(h):
    peer, holder = h.register("peer"), h.register("holder")
    seen = h.read()["revision"]
    reused = str(uuid.uuid4())
    assert h.apply(peer, _unit("first"), operation_id=reused)["status"] == "ok"
    assert h.checkpoint(peer)["status"] == "ok"
    assert _release(h, peer)["status"] == "ok"
    with h.service.store.transaction() as db:
        # Retention collected the first result while its event stayed behind
        # an older event it could not collect, so the operation ID is free again.
        db.execute("DELETE FROM receipts WHERE participant_id=? AND operation_id=?", (peer["participant_id"], reused))
    later = h.apply(peer, {**_unit("second"), "resources": [resource("other.py")]}, operation_id=reused)
    assert later["status"] == "ok", later
    refused = h.apply(holder, _unit(), expected_revision=seen)
    assert refused["error"] == "stale_revision", refused


# A relayed cooperation_apply counts as the relaying parent's own call (#782).

def _relayed_child(h, parent):
    return h.register("child", parent=parent, scope=[resource()], communication_mode="parent_relay")


def _relay(child):
    return {"subject_id": child["participant_id"], "expected_generation": child["generation"]}


def test_a_relayed_apply_refreshes_the_relaying_parent(h):
    parent = h.register("parent")
    child = _relayed_child(h, parent)
    h.now += 100
    assert h.apply(parent, {"kind": "heartbeat"}, **_relay(child))["status"] == "ok"
    assert _participant(h, parent)["last_seen"] == _participant(h, child)["last_seen"] == h.now
    h.now += 100  # 200 s after the parent's registration, 100 s after the relayed call
    assert _participant(h, parent)["status"] == "active"


def test_a_refused_relayed_apply_refreshes_neither_participant(h):
    parent = h.register("parent")
    child = _relayed_child(h, parent)
    registered = h.now
    h.now += 100
    refused = h.apply(parent, {"kind": "heartbeat"}, subject_id=child["participant_id"],
                      expected_generation=child["generation"] + 1)
    assert refused["error"] == "stale_generation", refused
    assert _participant(h, parent)["last_seen"] == _participant(h, child)["last_seen"] == registered


def test_a_relayed_unit_keeps_its_relaying_parent_live_until_its_checkpoint_due(h):
    parent = h.register("parent")
    child = _relayed_child(h, parent)
    due = h.apply(parent, _unit(), **_relay(child))["claims"][0]["checkpoint_due"]
    h.now = due - 1  # far past 120 s after the parent's last call, inside the relayed unit's window
    checkpoint = {"kind": "checkpoint", "checkpoint_id": "cp", "release_ready": True}
    assert h.apply(parent, checkpoint, **_relay(child))["status"] == "ok"
    claims = [{"claim_id": c["claim_id"], "expected_revision": c["revision"]}
              for c in h.read()["claims"] if c["participant_id"] == child["participant_id"]]
    assert h.apply(parent, {"kind": "release", "reason": "unit done", "claims": claims}, **_relay(child))["status"] == "ok"


def test_a_relaying_parent_that_stops_calling_is_suspected_once_the_relayed_window_closes(h):
    parent = h.register("parent")
    child = _relayed_child(h, parent)
    acquired_at = h.now
    due = h.apply(parent, _unit(), **_relay(child))["claims"][0]["checkpoint_due"]
    assert due == acquired_at + 300
    h.now = due
    assert _participant(h, parent)["status"] == "active"
    h.now = due + 1
    suspect = _participant(h, parent)
    assert (suspect["status"], suspect["reason"]) == ("suspect", "heartbeat_overdue")


def test_a_shorter_relayed_window_never_cuts_the_parents_own(h):
    parent = h.register("parent")
    child = _relayed_child(h, parent)
    own = h.acquire(parent, resource("parent.py"))["claims"][0]["checkpoint_due"]
    h.now += 100
    short = {**_unit(), "checkpoint": {"trigger": "unit done", "max_interval_seconds": 60}}
    assert h.apply(parent, short, **_relay(child))["status"] == "ok"
    h.now = own - 1  # past the relayed window and 120 s after the relayed call, inside the parent's own
    assert h.checkpoint(parent)["status"] == "ok"


@pytest.mark.parametrize("child_after", ["nothing", "release", "recover"])
def test_a_relaying_parents_allowance_excludes_until_the_relayed_window_closes(h, child_after):
    """#912's follow-up: a unit a parent relays counts as its own for the allowance it holds."""
    allowance = _allowance(UNKNOWN_REVIEWER)
    parent = h.register("parent", scope=[allowance, resource()])
    other = h.register("other", scope=[allowance])
    start = h.now
    assert h.acquire(parent, allowance)["status"] == "ok"
    for at in (100.0, 200.0):
        h.now = start + at
        assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    # Inside its own unit's window the parent registers a child and relays its unit.
    child = _relayed_child(h, parent)
    due = h.apply(parent, _unit(), **_relay(child))["claims"][0]["checkpoint_due"]
    assert due == start + 200 + WINDOW
    if child_after == "release":
        checkpoint = {"kind": "checkpoint", "checkpoint_id": "cp", "release_ready": True}
        assert h.apply(parent, checkpoint, **_relay(child))["status"] == "ok"
        claims = [{"claim_id": c["claim_id"], "expected_revision": c["revision"]}
                  for c in h.read()["claims"] if c["participant_id"] == child["participant_id"]]
        released = h.apply(parent, {"kind": "release", "reason": "unit done", "claims": claims}, **_relay(child))
        assert released["status"] == "ok", released
    elif child_after == "recover":
        assert h.recover(parent, subject=child)["status"] == "ok"
    # The parent calls no more. Past its own unit's window and 120 s after its last
    # call, the relayed unit's window keeps the allowance excluding, its last second
    # included, and frees it after.
    for at in (300.0, 400.0, 500.0):
        h.now = start + at
        assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
        assert h.acquire(other, allowance)["error"] == "claim_conflict"
    h.now = due + 1
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    assert h.acquire(other, allowance)["status"] == "ok"


def test_acquire_returns_guidance_on_fresh_and_replay_without_storing_it_in_receipts(h):
    """Acquire guidance names expected_revision on fresh and replay calls while keeping SQLite receipts clean."""
    actor = h.register("actor", scope=[resource("a.py"), _allowance(UNKNOWN_REVIEWER)])
    assert "cooperation_read before acquire" in actor["guidance"]

    op_id = "op-acquire-guided"
    action = {
        "kind": "acquire",
        "resources": [resource("a.py")],
        "work_unit_id": "unit-guided",
        "checkpoint": {"trigger": "unit done", "max_interval_seconds": 300},
    }
    first = h.apply(actor, action, operation_id=op_id)
    assert first["status"] == "ok"
    rev = first["revision"]
    assert f"expected_revision: {rev}" in first["guidance"]
    assert "claim_id" in first["guidance"]

    # Replaying the exact same operation_id returns identical response including guidance.
    replay = h.apply(actor, action, operation_id=op_id, expected_revision=rev - 1)
    assert replay == first

    # The persisted SQLite receipt stays rollback-compatible (no guidance column/key stored).
    with h.service.store.transaction() as db:
        row = db.execute(
            "SELECT body FROM receipts WHERE repository_id=? AND participant_id=? AND operation_id=?",
            (h.identity.repository_id, actor["participant_id"], op_id),
        ).fetchone()
    assert row is not None and "guidance" not in json.loads(row[0])


def test_claim_conflict_names_owner_and_next_step(h):
    """claim_conflict names the holder and next action across file, quota and committed-agreement conflicts."""
    owner = h.register("owner", scope=[resource("a.py"), _allowance(UNKNOWN_REVIEWER)])
    other = h.register("other", scope=[resource("a.py"), _allowance(UNKNOWN_REVIEWER)])
    assert h.acquire(owner, resource("a.py"))["status"] == "ok"
    file_conflict = h.acquire(other, resource("a.py"))
    assert file_conflict["error"] == "claim_conflict"
    assert file_conflict["owner"] == owner["participant_id"]
    assert owner["participant_id"] in file_conflict["message"]
    assert "propose" in file_conflict["message"]

    assert h.checkpoint(owner)["status"] == "ok"
    assert _release(h, owner)["status"] == "ok"
    assert h.acquire(owner, _allowance(UNKNOWN_REVIEWER))["status"] == "ok"
    quota_conflict = h.acquire(other, _allowance(UNKNOWN_REVIEWER))
    assert quota_conflict["error"] == "claim_conflict"
    assert quota_conflict["owner"] == owner["participant_id"]
    assert owner["participant_id"] in quota_conflict["message"]
    assert "next_free_at" in quota_conflict["message"]

    # Committed agreement conflict populates owner while preserving its exact message.
    assert h.checkpoint(owner, checkpoint_id="cp-2")["status"] == "ok"
    assert _release(h, owner)["status"] == "ok"
    agreement = h.apply(owner, h.proposal([owner, other], resources=[{**resource("a.py"), "owner": owner["participant_id"]}]))
    h.ack(owner, agreement["agreement"])
    assert h.ack(other, agreement["agreement"])["agreement"]["state"] == "committed"
    third = h.register("third", scope=[resource("a.py")])
    agreed_conflict = h.acquire(third, resource("a.py"))
    assert (agreed_conflict["error"], agreed_conflict["message"]) == (
        "claim_conflict", "Resource assigned by a committed agreement"
    )
    assert agreed_conflict["owner"] == owner["participant_id"]


# Only the model's own calls used to keep a participant live, and a model makes
# none while one of its tools runs or waits for an approval: on 2026-12-12 a
# holder waited 28 minutes inside one file copy and came back suspected. The
# session process between the client and the daemon lives as long as the client
# does, so it renews the lease instead, bounded by LEASE_TTL_SECONDS after the
# participant's own last call (#900).
PROCESS, OTHER_PROCESS = "p" * 43, "q" * 43


@contextmanager
def _through(h, lease):
    """The registrations and actions made inside arrive through the session process that sends ``lease``."""
    def carried(call):
        return lambda request, identity: call(request, identity, lease=lease)

    h.service.register, h.service.apply = carried(h.service.register), carried(h.service.apply)
    try:
        yield
    finally:
        del h.service.register, h.service.apply


def _held_through(h, lease=PROCESS, task="holder", **register):
    """A participant that registered and acquired a unit through ``lease``'s process, and when."""
    with _through(h, lease):
        holder = h.register(task, **register)
        assert h.acquire(holder)["status"] == "ok"
    return holder, h.now


def _renewed_until(h, moment, lease=PROCESS):
    """Renew every LEASE_RENEW_SECONDS up to ``moment`` with no call of the model; the last renewal's time."""
    while h.now + LEASE_RENEW_SECONDS <= moment:
        h.now += LEASE_RENEW_SECONDS
        renewed = h.service.renew_lease(lease)
        assert renewed["status"] == "ok", (h.now, renewed)
    return h.now


def _status(h, actor):
    participant = _participant(h, actor)
    return participant["status"], participant.get("reason")


def _bridge_cadence():
    """Each bridge's lease timing, in seconds, from its source.

    The default renewal interval, the time it waits for one answer, and how long it goes on
    without an answer after the last one or after a binding call.
    """
    bridges = Path(__file__).resolve().parents[1] / "bridge"
    spec = importlib.util.spec_from_file_location("agents_core_stdio_bridge_cadence", bridges / "stdio.py")
    python = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(python)
    node = (bridges / "stdio.mjs").read_text(encoding="utf-8")

    def seconds(name):
        return int(re.search(rf"^const {name} = ([0-9_]+);", node, re.MULTILINE).group(1).replace("_", "")) / 1000

    return {"stdio.py": (python.LEASE_INTERVAL, python.LEASE_TIMEOUT, python.LEASE_UNANSWERED_FOR),
            "stdio.mjs": (seconds("LEASE_INTERVAL_MS"), seconds("LEASE_TIMEOUT_MS"), seconds("LEASE_UNANSWERED_MS"))}


def _bridge_interval_bounds():
    """The range of renew_after each bridge takes from an answer, in seconds, from its source."""
    bridges = Path(__file__).resolve().parents[1] / "bridge"
    spec = importlib.util.spec_from_file_location("agents_core_stdio_bridge_bounds", bridges / "stdio.py")
    python = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(python)
    node = (bridges / "stdio.mjs").read_text(encoding="utf-8")

    def constant(name):
        return float(re.search(rf"^const {name} = ([0-9.]+);", node, re.MULTILINE).group(1))

    return {"stdio.py": python.LEASE_INTERVAL_BOUNDS,
            "stdio.mjs": (constant("LEASE_INTERVAL_MIN"), constant("LEASE_INTERVAL_MAX"))}


def test_a_renewing_session_process_keeps_a_silent_participant_live(h):
    holder, start = _held_through(h)
    # Twenty minutes with no call of the model: four times its unit's window.
    _renewed_until(h, start + 1200)
    assert _status(h, holder) == ("active", None)
    # Its next call goes through on the generation it registered with: nothing lapsed.
    checkpoint = h.checkpoint(holder)
    assert (checkpoint["status"], checkpoint["generation"]) == ("ok", 1), checkpoint


def test_a_participant_goes_overdue_at_the_deadline_once_its_process_stops_renewing(h):
    holder, start = _held_through(h)
    last = _renewed_until(h, start + 1200)
    h.now = last + HEARTBEAT_DEADLINE_SECONDS
    assert _status(h, holder) == ("active", None)
    h.now = last + HEARTBEAT_DEADLINE_SECONDS + 1
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")
    assert _suspected(h.checkpoint(holder), holder)


@pytest.mark.parametrize("bridge", ["stdio.py", "stdio.mjs"])
def test_two_renewals_lost_in_a_row_do_not_lapse_the_lease(h, bridge):
    # The tolerance rests on three numbers kept in three files, so the bridge's own are read here:
    # a longer default interval or timeout in either bridge would bring back one tolerated loss.
    interval, timeout, _ = _bridge_cadence()[bridge]
    assert interval == LEASE_RENEW_SECONDS
    holder, start = _held_through(h)
    # Past the unit's window, where only the lease keeps the silent holder live.
    last = _renewed_until(h, start + 2 * WINDOW)
    # The bridge waits at most its interval after each answer and its whole timeout for the two that
    # never come, so the third renewal arrives this long after the last accepted one.
    h.now = last + 3 * interval + 2 * timeout
    assert h.service.renew_lease(PROCESS)["status"] == "ok"
    assert _status(h, holder) == ("active", None)
    # A third lost renewal is one too many.
    h.now += 4 * interval + 3 * timeout
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")


@pytest.mark.parametrize("bridge", ["stdio.py", "stdio.mjs"])
def test_a_bridge_asks_as_long_as_a_renewal_can_still_help(h, bridge):
    # Nothing a bridge remembers of the last answer shows that asking has become useless, since the
    # coordinator may only be away and its next start opens a window. The absolute bound does.
    interval, timeout, unanswered_for = _bridge_cadence()[bridge]
    assert unanswered_for == LEASE_TTL_SECONDS
    holder, start = _held_through(h)
    # The coordinator is away until a minute before the bridge would give up. The first renewal
    # after its start comes an interval and a timeout later at most, inside the window, and helps.
    _restart(h, down=unanswered_for - 60)
    assert interval + timeout < 60 < RECONNECT_WINDOW_SECONDS
    h.now += interval + timeout
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    assert _state(h, holder) == ("active", None, h.service.epoch)
    # From the moment the bridge stops, no renewal helps any more, though the window is still open.
    h.now = start + unanswered_for
    assert h.service.renew_lease(PROCESS)["renewed"] == 0


def test_a_participant_still_renewed_past_the_absolute_ttl_is_suspected(h):
    holder, start = _held_through(h)
    # The process keeps renewing, but the model has made no call for the whole
    # bound: a live process says nothing about a hung session.
    _renewed_until(h, start + LEASE_TTL_SECONDS)
    assert _status(h, holder) == ("active", None)
    h.now = start + LEASE_TTL_SECONDS + 1
    refused = h.service.renew_lease(PROCESS)
    assert (refused["status"], refused["error"]) == ("error", "unauthorized_actor"), refused
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")
    assert all(claim["quarantined"] for claim in h.read()["claims"])


def test_the_absolute_ttl_counts_from_the_participants_own_last_call(h):
    holder, start = _held_through(h)
    _renewed_until(h, start + 1800)
    with _through(h, PROCESS):
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    called = h.now
    # Past the bound counted from the acquire, inside the one counted from that call.
    _renewed_until(h, start + LEASE_TTL_SECONDS + 600)
    assert _status(h, holder) == ("active", None)
    _renewed_until(h, called + LEASE_TTL_SECONDS)
    h.now = called + LEASE_TTL_SECONDS + 1
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")


def test_a_renewal_from_a_process_that_does_not_hold_the_lease_is_refused(h):
    holder, start = _held_through(h)
    for at in (100.0, 200.0, WINDOW):
        h.now = start + at
        refused = h.service.renew_lease(OTHER_PROCESS)
        assert (refused["status"], refused["error"]) == ("error", "unauthorized_actor"), refused
    # It renewed nothing: the holder lapses when its window closes, as with no process at all.
    assert _status(h, holder) == ("active", None)
    h.now = start + WINDOW + 1
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")


@pytest.mark.parametrize("lease", [None, "", "short", "p" * 31, "p" * 129, "p" * 42 + "!", 7, ["p" * 43]])
def test_a_renewal_needs_a_lease_key(h, lease):
    _held_through(h)
    refused = h.service.renew_lease(lease)
    assert (refused["status"], refused["error"]) == ("error", "invalid_request"), refused


def test_a_participant_registered_without_a_session_process_has_no_lease(h):
    holder = h.register("holder")
    start = h.now
    assert h.acquire(holder)["status"] == "ok"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM participant_leases").fetchone()[0] == 0
    # A call that names an unusable key binds as little as one that names none.
    with _through(h, "not a key"):
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM participant_leases").fetchone()[0] == 0
    h.now = start + WINDOW + 1
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")


def test_the_process_of_the_latest_accepted_call_holds_the_lease(h):
    holder, start = _held_through(h)
    # The session resumes in another process, which carries its next call.
    h.now = start + 100
    with _through(h, OTHER_PROCESS):
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    _renewed_until(h, start + 1200, OTHER_PROCESS)
    assert _status(h, holder) == ("active", None)


def test_a_call_without_a_session_process_leaves_the_lease_where_it_was(h):
    holder, start = _held_through(h)
    h.now = start + 100
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    _renewed_until(h, start + 1200)
    assert _status(h, holder) == ("active", None)


def test_a_refused_or_replayed_call_does_not_move_the_lease(h):
    holder, start = _held_through(h)
    h.now = start + 100
    with _through(h, OTHER_PROCESS):
        stale = h.apply(holder, {"kind": "heartbeat"}, expected_generation=holder["generation"] + 1)
        assert stale["error"] == "stale_generation", stale
    with _through(h, PROCESS):
        request = h.request(holder, {"kind": "heartbeat"})
        assert h.service.apply(request, h.identity)["status"] == "ok"
    with _through(h, OTHER_PROCESS):
        assert h.service.apply(request, h.identity)["status"] == "ok"  # answered from its receipt
    assert h.service.renew_lease(OTHER_PROCESS)["error"] == "unauthorized_actor"
    assert h.service.renew_lease(PROCESS)["status"] == "ok"


def test_a_renewal_does_not_bring_back_a_participant_that_has_lapsed(h):
    holder, start = _held_through(h)
    # The process missed its renewals, say across a suspended machine, and nobody
    # has read the journal since, so the lapse is not recorded yet.
    h.now = start + WINDOW + 1
    refused = h.service.renew_lease(PROCESS)
    assert (refused["status"], refused["error"]) == ("error", "unauthorized_actor"), refused
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")
    # Nor one that is already suspected: only recover does, and renewals then count again.
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    with _through(h, PROCESS):
        assert h.recover(holder)["status"] == "ok"
        assert h.acquire(holder)["status"] == "ok"
    _renewed_until(h, h.now + 1200)
    assert _status(h, holder) == ("active", None)


def test_a_renewal_reads_the_clock_once_it_holds_the_journal(h, monkeypatch):
    # The holder is live at the deadline itself, and the deadline passes while the renewal waits
    # for the journal's lock: a time read before that wait would extend a participant that lapsed.
    holder, start = _held_through(h)
    h.now = start + WINDOW
    held = h.service.store.transaction
    waited = []

    @contextmanager
    def after_a_wait(*args, **kwargs):
        with held(*args, **kwargs) as db:
            if not waited:
                waited.append(h.now)
                h.now += 1
            yield db

    monkeypatch.setattr(h.service.store, "transaction", after_a_wait)
    refused = h.service.renew_lease(PROCESS)
    assert waited == [start + WINDOW]
    assert (refused["status"], refused.get("error")) == ("error", "unauthorized_actor"), refused
    monkeypatch.undo()
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")


def test_a_renewal_is_no_act_of_the_model(h):
    holder, start = _held_through(h)
    before = h.read()
    h.now = start + 100
    renewed = h.service.renew_lease(PROCESS)
    # The unit's window outlasts the 120 seconds this renewal gives, so it decides how long
    # the holder stays live if no further renewal arrives.
    assert renewed == {"protocol": PROTOCOL, "status": "ok", "renewed": 1, "renew_after": LEASE_RENEW_SECONDS,
                       "renew_for": WINDOW - 100, "live_for": WINDOW - 100}
    after = h.read()
    # No revision, event, status or last_seen moves, so peers keep their decisions
    # and the bound keeps counting from the model's own last call.
    assert (after["revision"], after["snapshot_cursor"]) == (before["revision"], before["snapshot_cursor"])
    assert after["participants"] == before["participants"]
    assert _participant(h, holder)["last_seen"] == start
    with h.service.store.transaction(write=False) as db:
        stored = [json.loads(row[0]) for row in db.execute("SELECT body FROM participants")]
        leases = db.execute("SELECT participant_id, holder, generation FROM participant_leases").fetchall()
    # The lease stays out of the participant body, whose schema clients hold closed,
    # and the journal keeps the key's digest, never the key.
    assert all(set(body) <= set(Participant.model_fields) for body in stored)
    assert [tuple(row) for row in leases] == [(holder["participant_id"], hashlib.sha256(PROCESS.encode()).hexdigest(), 1)]


# A process proves that its client runs, not that the model behind a participant still works:
# a conversation that ended, was cleared or lost its context leaves its participant behind in a
# process that goes on renewing. So a renewal carries only what costs no other session anything.
def test_a_session_process_never_vouches_for_an_external_allowance(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        holder = h.register("holder", scope=[allowance])
        due = h.acquire(holder, allowance)["claims"][0]["checkpoint_due"]
    other = h.register("other", scope=[allowance])
    # The holder's conversation is gone, its process is not: every renewal extends nothing,
    # and the reviewer frees when the holder's window closes, exactly as with no process.
    # Until then the answer says how long the holder stays live, so the process keeps asking.
    while h.now + LEASE_RENEW_SECONDS <= due:
        h.now += LEASE_RENEW_SECONDS
        renewed = h.service.renew_lease(PROCESS)
        assert (renewed["status"], renewed["renewed"], renewed["renew_for"], renewed["live_for"]) == (
            "ok", 0, due - h.now, due - h.now), renewed
        assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
        assert h.acquire(other, allowance)["error"] == "claim_conflict"
    h.now = due + 1
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")
    assert h.acquire(other, allowance)["status"] == "ok"


def test_an_abandoned_allowance_does_not_block_its_own_successor_in_the_same_process(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        abandoned = h.register("abandoned", scope=[allowance, resource()])
        # A unit on a file and an allowance together is no more carried than the allowance alone.
        due = h.acquire(abandoned, allowance, resource())["claims"][0]["checkpoint_due"]
        # The conversation starts over in the same client and registers again through the same process.
        successor = h.register("successor", scope=[allowance, resource("next.py")])
        assert h.acquire(successor, resource("next.py"))["status"] == "ok"
    # The process's renewals carry the successor's unit and nothing of the abandoned participant.
    while h.now + LEASE_RENEW_SECONDS <= due:
        h.now += LEASE_RENEW_SECONDS
        assert h.service.renew_lease(PROCESS)["renewed"] == 1
    h.now = due + 1
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    assert (_status(h, abandoned), _status(h, successor)) == (("suspect", "heartbeat_overdue"), ("active", None))
    with _through(h, PROCESS):
        assert h.checkpoint(successor)["status"] == "ok"
        assert _release(h, successor)["status"] == "ok"
        assert h.acquire(successor, allowance)["status"] == "ok"


def test_a_session_process_does_not_vouch_for_an_allowance_a_committed_agreement_assigns(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        proposer, owner = h.register("proposer", scope=[allowance]), h.register("owner", scope=[allowance])
        assert h.service.renew_lease(PROCESS)["renewed"] == 2
        proposal = h.apply(proposer, h.proposal([proposer, owner], owner=owner,
                                                resources=[{**allowance, "owner": owner["participant_id"]}]))["agreement"]
        h.ack(proposer, proposal)
        assert h.ack(owner, proposal)["agreement"]["state"] == "committed"
    committed = h.now
    # The owner holds nothing yet, but the agreement keeps the reviewer for it while it is
    # live, so only the proposer, which holds and is assigned nothing, is carried.
    h.now = committed + HEARTBEAT_DEADLINE_SECONDS
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    h.now = committed + HEARTBEAT_DEADLINE_SECONDS + 1
    assert (_status(h, owner), _status(h, proposer)) == (("suspect", "heartbeat_overdue"), ("active", None))
    # Once the agreement binds nobody any more, the owner is like any idle participant again.
    with _through(h, PROCESS):
        assert h.recover(owner)["status"] == "ok"
        assert h.apply(proposer, {"kind": "cancel", "agreement_id": "agreement", "reason": "round over"})["status"] == "ok"
    assert h.service.renew_lease(PROCESS)["renewed"] == 2


def test_an_assignment_that_a_recovery_left_behind_stops_no_renewal(h):
    """CodeRabbit on #1191: the suspended agreement of the generation before kept the recovered owner from being
    carried, although it excludes nobody any more, so the owner of a file lapsed inside its next long tool call."""
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        owner = h.register("owner", scope=[allowance, resource()])
        proposal = h.apply(owner, h.proposal([owner], owner=owner,
                                             resources=[{**allowance, "owner": owner["participant_id"]}]))["agreement"]
        assert h.ack(owner, proposal)["agreement"]["state"] == "committed"
        assert h.service.renew_lease(PROCESS)["renewed"] == 0
        h.now += HEARTBEAT_DEADLINE_SECONDS + 1
        assert _status(h, owner) == ("suspect", "heartbeat_overdue")
        assert [agreement["state"] for agreement in h.read()["agreements"]] == ["suspended"]
        assert h.recover(owner)["status"] == "ok"
        assert h.acquire(owner)["status"] == "ok"
    _renewed_until(h, h.now + 1200)
    assert _status(h, owner) == ("active", None)


@pytest.mark.parametrize("state", ["committed", "active", "checkpointed", "suspended"])
def test_an_agreement_holds_the_owner_of_its_allowance_out_in_every_state_that_assigns(h, state):
    # The owner works on the file the agreement assigns it as well, so what holds it out is the
    # assignment of the allowance and never a claim on one.
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        owner = h.register("owner", scope=[resource("agreed.py"), allowance])
    peer = h.register("peer", scope=[resource("agreed.py"), allowance])
    proposal = h.apply(peer, h.proposal([peer, owner], owner=owner, resources=[
        {**resource("agreed.py"), "owner": owner["participant_id"]}, {**allowance, "owner": owner["participant_id"]}]))["agreement"]
    h.ack(peer, proposal)
    assert h.ack(owner, proposal)["agreement"]["state"] == "committed"
    if state != "committed":
        assert h.acquire(owner, resource("agreed.py"), agreement_id="agreement")["status"] == "ok"
    if state == "checkpointed":
        assert h.checkpoint(owner, agreement_id="agreement")["status"] == "ok"
    if state == "suspended":
        h.now += HEARTBEAT_DEADLINE_SECONDS + 1  # the peer goes quiet, the owner works inside its unit's window
        assert _status(h, peer) == ("suspect", "heartbeat_overdue")
    assert (_agreement_state(h), _status(h, owner)) == (state, ("active", None))
    assert h.service.renew_lease(PROCESS)["renewed"] == 0
    # Once the agreement binds nobody any more, the owner is carried like any holder of a file.
    assert h.apply(owner, {"kind": "cancel", "agreement_id": "agreement", "reason": "round over"})["status"] == "ok"
    assert h.service.renew_lease(PROCESS)["renewed"] == 1


@pytest.mark.parametrize("acknowledged", [False, True], ids=["unseen by the holder", "acknowledged by the holder"])
@pytest.mark.parametrize("timeout", [86400, 60], ids=["still open", "expired with nobody to record it"])
def test_a_proposal_nobody_committed_does_not_stop_a_holders_renewals(h, timeout, acknowledged):
    """Any registered session can propose, so naming a holder as an allowance's owner must cost it nothing."""
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder, start = _held_through(h, scope=[resource(), allowance])
    _renewed_until(h, start + 600)
    peer = h.register("peer", scope=[resource(), allowance])
    proposal = h.apply(peer, h.proposal([peer, holder], owner=holder, acknowledgement_timeout_seconds=timeout,
                                        resources=[{**allowance, "owner": holder["participant_id"]}]))["agreement"]
    if acknowledged:
        assert h.ack(holder, proposal)["agreement"]["state"] == "proposed"
    # The holder's model then sits in one tool call for twenty minutes, and every renewal carries it.
    for _ in range(1200 // LEASE_RENEW_SECONDS):
        h.now += LEASE_RENEW_SECONDS
        assert h.service.renew_lease(PROCESS)["renewed"] == 1, h.now
    assert _status(h, holder) == ("active", None)
    assert _agreement_state(h) == ("proposed" if timeout > 1200 else "expired")
    assert not h.read()["claims"][0]["quarantined"]
    # Nothing was kept for the holder meanwhile: a third session takes the allowance.
    third = h.register("third", scope=[allowance])
    assert h.acquire(third, allowance)["status"] == "ok"
    assert h.checkpoint(holder)["status"] == "ok"


def test_a_commit_ends_the_renewals_of_an_assignee_that_fell_silent(h):
    # Carried while the agreement was only proposed, the assignee is live when the last party
    # commits it. From then on no renewal extends it, so the allowance is kept for it no longer
    # than the last renewal before the commit gave.
    allowance = _allowance(UNKNOWN_REVIEWER)
    peer, other = h.register("peer", scope=[allowance]), h.register("other", scope=[allowance])
    with _through(h, PROCESS):
        owner = h.register("owner", scope=[allowance])
    proposal = h.apply(peer, h.proposal([peer, owner], owner=owner,
                                        resources=[{**allowance, "owner": owner["participant_id"]}]))["agreement"]
    h.ack(owner, proposal)
    for _ in range(6):
        last = _renewed_until(h, h.now + 90)
        for actor in (peer, other):
            assert h.apply(actor, {"kind": "heartbeat"})["status"] == "ok"
    assert h.ack(peer, proposal)["agreement"]["state"] == "committed"
    for at in (LEASE_RENEW_SECONDS, HEARTBEAT_DEADLINE_SECONDS):
        h.now = last + at
        assert h.service.renew_lease(PROCESS)["renewed"] == 0
        assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
        assert h.acquire(other, allowance)["error"] == "claim_conflict"
    h.now = last + HEARTBEAT_DEADLINE_SECONDS + 1
    assert h.acquire(other, allowance)["status"] == "ok"
    assert _status(h, owner) == ("suspect", "heartbeat_overdue")


def test_an_answer_names_the_time_of_the_longest_lived_participant(h):
    # One process carries an allowance holder inside its unit, which it may not vouch for, and an
    # idle participant it renews. live_for names the time of whichever stays live longer.
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        holder = h.register("holder", scope=[allowance])
        due = h.acquire(holder, allowance)["claims"][0]["checkpoint_due"]
        idle = h.register("idle")
    h.now += LEASE_RENEW_SECONDS
    answer = h.service.renew_lease(PROCESS)
    assert (answer["renewed"], answer["live_for"], answer["renew_for"]) == (1, due - h.now, due - h.now), answer
    _renewed_until(h, due - 10)
    h.now = due - 10
    answer = h.service.renew_lease(PROCESS)
    # The wait it names holds for the time the held-out holder has left, not for the idle one's.
    assert (answer["renewed"], answer["live_for"], answer["renew_for"]) == (1, HEARTBEAT_DEADLINE_SECONDS, 10), answer
    assert (_status(h, holder), _status(h, idle)) == (("active", None), ("active", None))


def _assigned_allowance(h, peer, owner, allowance):
    """Commit an agreement of the two that assigns ``owner`` the allowance; when the owner made its last call for it."""
    proposal = h.apply(peer, h.proposal([peer, owner], owner=owner,
                                        resources=[{**allowance, "owner": owner["participant_id"]}]))["agreement"]
    h.ack(peer, proposal)
    assert h.ack(owner, proposal)["agreement"]["state"] == "committed"
    return h.now


def test_a_participant_an_agreement_stops_assigning_is_carried_again(h):
    # Not vouching for an assignee is a decision about now: another party's cancel lifts it while
    # the assignee is still live, and the process, which holds nothing else, must not have stopped
    # asking in the meantime.
    allowance = _allowance(UNKNOWN_REVIEWER)
    peer = h.register("peer", scope=[allowance])
    with _through(h, PROCESS):
        owner = h.register("owner", scope=[allowance])
    assigned = _assigned_allowance(h, peer, owner, allowance)
    h.now = assigned + LEASE_RENEW_SECONDS
    waiting = h.service.renew_lease(PROCESS)
    assert (waiting["status"], waiting["renewed"]) == ("ok", 0), waiting
    assert waiting["live_for"] == HEARTBEAT_DEADLINE_SECONDS - LEASE_RENEW_SECONDS
    assert h.apply(peer, {"kind": "cancel", "agreement_id": "agreement", "reason": "round over"})["status"] == "ok"
    h.now = assigned + 2 * LEASE_RENEW_SECONDS
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    _renewed_until(h, assigned + 1200)
    assert _status(h, owner) == ("active", None)


@pytest.mark.parametrize("companion", [None, "idle", "holder"])
def test_a_lift_late_in_the_window_still_finds_the_process_asking(h, companion):
    # The process follows the waits the answers name, each answer arriving half a second
    # after its wait. A peer's cancel 20 seconds before the owner's deadline, inside the last
    # 30-second interval, is in time only because the answers name shorter waits near the end,
    # also beside a longer-lived participant in the same process: an idle one, which every
    # answer extends, or an allowance holder inside its unit, which none does.
    allowance, other = _allowance(UNKNOWN_REVIEWER), _allowance("Other-Reviewer[bot]")
    peer = h.register("peer", scope=[allowance])
    with _through(h, PROCESS):
        owner = h.register("owner", scope=[allowance])
        if companion == "idle":
            h.register("idle")
        elif companion == "holder":
            holder = h.register("holder", scope=[other])
            assert h.acquire(holder, other)["status"] == "ok"
    assigned = _assigned_allowance(h, peer, owner, allowance)
    lift_at, lifted, carried = assigned + HEARTBEAT_DEADLINE_SECONDS - 20, False, 1 + (companion == "idle")
    for _ in range(20):
        answer = h.service.renew_lease(PROCESS)
        assert answer["status"] == "ok", (h.now - assigned, answer)
        if answer["renewed"] == carried:
            break
        assert answer["renewed"] == carried - 1, answer
        arrival = h.now + answer["renew_after"] + 0.5
        if not lifted and arrival >= lift_at:
            h.now = lift_at
            cancel = {"kind": "cancel", "agreement_id": "agreement", "reason": "round over"}
            assert h.apply(peer, cancel)["agreement"]["state"] == "cancelled"
            lifted = True
        h.now = arrival
    assert lifted and answer["renewed"] == carried, answer
    assert h.now <= assigned + HEARTBEAT_DEADLINE_SECONDS
    _renewed_until(h, h.now + 600)
    assert _status(h, owner) == ("active", None)


def test_the_wait_an_answer_names_stays_inside_what_the_bridges_take(h):
    # Half the time a held-out participant has left, never under a second and never over an interval.
    allowance = _allowance(UNKNOWN_REVIEWER)
    with _through(h, PROCESS):
        holder = h.register("holder", scope=[allowance])
        due = h.acquire(holder, allowance)["claims"][0]["checkpoint_due"]
    for left, wait in ((WINDOW - 1, LEASE_RENEW_SECONDS), (50, 25), (1.5, LEASE_RENEW_MIN_SECONDS), (0, LEASE_RENEW_MIN_SECONDS)):
        h.now = due - left
        answer = h.service.renew_lease(PROCESS)
        assert (answer["renewed"], answer["renew_after"], answer["renew_for"]) == (0, wait, left), (left, answer)
    for bridge, (low, high) in _bridge_interval_bounds().items():
        assert low <= LEASE_RENEW_MIN_SECONDS and LEASE_RENEW_SECONDS <= high, bridge


@pytest.mark.parametrize("ended_by", ["restart", "lapse"])
def test_a_lease_ends_with_the_generation_it_was_granted_for(h, ended_by):
    # The holder comes back through a client without the process that vouched for it, which
    # still runs: its grant was for the execution that ended, so it renews nothing now.
    holder, start = _held_through(h)
    if ended_by == "restart":
        _restart(h)
    # Past its unit's window, which outlasts the one a start gives.
    h.now = start + WINDOW + 1
    assert _status(h, holder) == ("suspect", {"restart": "coordinator_restart", "lapse": "heartbeat_overdue"}[ended_by])
    assert h.recover(holder)["status"] == "ok"
    recovered = h.now
    assert _status(h, holder) == ("active", None)
    refused = h.service.renew_lease(PROCESS)
    assert (refused["status"], refused["error"]) == ("error", "unauthorized_actor"), refused
    # Nor does the old grant keep it live in anyone's reading of the journal.
    h.now = recovered + HEARTBEAT_DEADLINE_SECONDS + 1
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")
    # Its own next binding call through a process grants the new generation again.
    assert h.recover(holder)["status"] == "ok"
    with _through(h, PROCESS):
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    _renewed_until(h, h.now + 1200)
    assert _status(h, holder) == ("active", None)


def test_a_session_process_does_not_keep_a_place_in_the_ready_queue(h):
    with _through(h, PROCESS):
        waiting, idle = h.register("waiting"), h.register("idle")
        assert h.apply(waiting, _intent([resource("wanted.py")]))["status"] == "ok"
    start = h.now
    # A declared next unit refuses the conflicting acquires queued behind it, so a
    # participant that only waits is carried no longer than its own calls carry it.
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    h.now = start + HEARTBEAT_DEADLINE_SECONDS
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    h.now = start + HEARTBEAT_DEADLINE_SECONDS + 1
    assert (_status(h, waiting), _status(h, idle)) == (("suspect", "heartbeat_overdue"), ("active", None))


def test_a_unit_acquired_from_a_declared_intent_and_a_file_assignment_are_carried(h):
    with _through(h, PROCESS):
        holder, peer = h.register("holder"), h.register("peer")
        # The intent stays on the participant while it works the unit it declared.
        assert h.apply(holder, _intent([resource("wanted.py")]))["status"] == "ok"
        assert h.acquire(holder, resource("wanted.py"))["status"] == "ok"
        # An agreement that assigns a file keeps blocking whoever is live, so its owner is carried too.
        proposal = h.apply(holder, h.proposal([holder, peer], owner=peer,
                                              resources=[{**resource("assigned.py"), "owner": peer["participant_id"]}]))["agreement"]
        h.ack(holder, proposal)
        assert h.ack(peer, proposal)["agreement"]["state"] == "committed"
    start = h.now
    assert _participant(h, holder)["intent"]
    _renewed_until(h, start + 2 * WINDOW)
    assert h.service.renew_lease(PROCESS)["renewed"] == 2
    assert _status(h, holder) == _status(h, peer) == ("active", None)
    # Nobody lapsed, so the agreement was never suspended.
    assert _agreement_state(h) == "committed"


def test_a_relaying_process_holds_the_leases_of_the_parent_and_its_child(h):
    with _through(h, PROCESS):
        parent = h.register("parent")
        child = _relayed_child(h, parent)
        start = h.now
        assert h.apply(parent, _unit(), **_relay(child))["status"] == "ok"
    h.now = start + LEASE_RENEW_SECONDS
    assert h.service.renew_lease(PROCESS)["renewed"] == 2
    _renewed_until(h, start + 1200)
    assert _status(h, parent) == _status(h, child) == ("active", None)
    # A relayed call is the parent's own call too, so the process that a parent resumed in takes both leases.
    with _through(h, OTHER_PROCESS):
        assert h.apply(parent, {"kind": "heartbeat"}, **_relay(child))["status"] == "ok"
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    assert h.service.renew_lease(OTHER_PROCESS)["renewed"] == 2
    _renewed_until(h, h.now + 1200, OTHER_PROCESS)
    assert _status(h, parent) == _status(h, child) == ("active", None)


def _child_with_its_own_process(h):
    """A parent that registered its child through PROCESS, and the child, which acquired its unit through OTHER_PROCESS."""
    with _through(h, PROCESS):
        parent = h.register("parent")
        child = h.register("child", parent=parent, scope=[resource()])
    with _through(h, OTHER_PROCESS):
        assert h.acquire(child)["status"] == "ok"
    return parent, child


def test_a_relayed_call_takes_no_lease_from_the_childs_own_process(h):
    """One relayed call must not end the child together with its parent while the child's own process still runs."""
    parent, child = _child_with_its_own_process(h)
    with _through(h, PROCESS):
        assert h.apply(parent, {"kind": "heartbeat"}, **_relay(child))["status"] == "ok"
    # The parent's client exits. The child's model sits in one tool call, and its process goes on renewing.
    _renewed_until(h, h.now + 1200, OTHER_PROCESS)
    assert _status(h, parent) == ("suspect", "heartbeat_overdue")
    assert _status(h, child) == ("active", None)
    assert not h.read()["claims"][0]["quarantined"]
    assert h.checkpoint(child)["status"] == "ok"


def test_a_child_whose_own_process_ended_is_carried_by_the_parent_that_relays_for_it(h):
    parent, child = _child_with_its_own_process(h)
    # OTHER_PROCESS renews nothing any more. The parent takes the child over with one relayed call.
    with _through(h, PROCESS):
        assert h.apply(parent, {"kind": "heartbeat"}, **_relay(child))["status"] == "ok"
    last = _renewed_until(h, h.now + 1200)
    assert _status(h, parent) == _status(h, child) == ("active", None)
    # Then both lapse with the only process that still carried them.
    h.now = last + HEARTBEAT_DEADLINE_SECONDS + 1
    assert _status(h, parent) == _status(h, child) == ("suspect", "heartbeat_overdue")


@pytest.mark.parametrize(("calls", "holders"), [
    ("", "A"), ("relay A", "A"),
    # The parent resumes in C. Its own call moves only its own lease, the next relayed one the child's too.
    ("relay C", "C"), ("parent C", "A"), ("parent C, relay C", "C"),
    # The child calls through its parent's process, which is then its own as well.
    ("own A", "A"), ("own A, relay A", "A"), ("own A, relay C", "AC"), ("own A, parent C, relay C", "AC"),
    # The child has a process of its own, which no relayed call takes the lease from.
    ("own B", "B"), ("own B, relay A", "AB"), ("own B, relay A, relay C", "BC"), ("own B, parent C, relay C", "BC"),
    # Its own next call leaves that process alone with it, also a new one.
    ("own B, relay A, own B", "B"), ("own B, relay A, own C", "C"),
    # A relayed recovery starts a new execution, for which the earlier one's process speaks no more.
    ("own B, recover A", "A"), ("own B, recover A, own B", "B"),
])
def test_a_child_is_renewed_by_its_own_process_and_by_the_one_its_parent_calls_from(h, calls, holders):
    processes = {"A": PROCESS, "B": OTHER_PROCESS, "C": "r" * 43}
    with _through(h, PROCESS):
        parent = h.register("parent")
        child = h.register("child", parent=parent, scope=[resource()])
    parents = "A"
    for who, process in (call.split() for call in calls.split(", ") if call):
        with _through(h, processes[process]):
            if who == "recover":
                recovered = h.recover(parent, subject=child)
                assert recovered["status"] == "ok", recovered
                child["generation"] = recovered["generation"]
            else:
                caller, relayed = (child, {}) if who == "own" else (parent, _relay(child) if who == "relay" else {})
                assert h.apply(caller, {"kind": "heartbeat"}, **relayed)["status"] == "ok"
        parents = parents if who == "own" else process
    # Each process renews the parent when it carried its latest call, and the child when it holds one of its
    # grants: once, also when it holds both.
    renewed = {process: h.service.renew_lease(lease).get("renewed", 0) for process, lease in processes.items()}
    assert renewed == {process: (process == parents) + (process in holders) for process in processes}


def test_a_handed_unit_never_cuts_the_time_a_renewal_gave(h):
    # A renewal moves the same window a unit does, and a shorter unit must not move it back: here
    # the unit's own time is over at the handoff, and only the renewal keeps the new owner live.
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    with _through(h, PROCESS):
        old, new = h.register("old"), h.register("new")
        claims = h.acquire(old, resource("handed.py"))["claims"]
        proposal = h.apply(old, h.proposal([old, new], owner=new, pattern="handoff", checkpoint=short,
                                           resources=[{**resource("handed.py"), "owner": new["participant_id"]}]))["agreement"]
        h.ack(old, proposal)
        assert h.checkpoint(old)["status"] == "ok"
        assert h.ack(new, proposal, accepted_checkpoint="cp")["agreement"]["state"] == "committed"
    acknowledged = h.now
    h.now = acknowledged + 100
    assert h.service.renew_lease(PROCESS)["renewed"] == 2
    handed = h.apply(old, _handoff(old, new, claims))
    assert handed["claims"][0]["checkpoint_due"] == acknowledged + 60, handed
    h.now += HEARTBEAT_DEADLINE_SECONDS
    assert _status(h, new) == ("active", None)
    h.now += 1
    assert _status(h, new) == ("suspect", "heartbeat_overdue")


def test_a_journal_from_before_the_lease_table_gains_it_on_start(h):
    holder, _ = _held_through(h)
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("DROP TABLE participant_leases")
    h.service.start()
    with h.service.store.transaction(write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    # The next call that arrives through the process binds it; the restart itself cost nobody a recover.
    with _through(h, PROCESS):
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    _renewed_until(h, h.now + 1200)
    assert _status(h, holder) == ("active", None)


def test_a_grant_of_an_earlier_generation_gives_no_time_whatever_the_clock_order(h):
    # A recovery reads the clock before it waits for the journal's lock, so a renewal committed
    # while it waited can carry a time later than the last_seen that the recovery, through a
    # client without the process, then commits. That grant names the ended generation.
    holder, start = _held_through(h)
    h.now = start + 10
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    h.now = start + 5
    assert h.recover(holder)["status"] == "ok"
    h.now = start + 5 + HEARTBEAT_DEADLINE_SECONDS
    assert _status(h, holder) == ("active", None)
    h.now += 1
    assert _status(h, holder) == ("suspect", "heartbeat_overdue")


@pytest.mark.parametrize("columns", [("renewed_at REAL NOT NULL",), ("renewed_at REAL NOT NULL", "generation INTEGER NOT NULL"),
                                     ("generation INTEGER NOT NULL",)],
                         ids=["a time and no generation", "a time and a generation", "one process for each participant"])
def test_a_lease_table_of_an_earlier_build_is_replaced_on_start(h, columns):
    """Earlier builds of #900 kept the time of the last renewal with the grant, at first without a generation,
    and then knew one process for each participant."""
    holder, _ = _held_through(h)
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("DROP TABLE participant_leases")
        db.execute("CREATE TABLE participant_leases (participant_id TEXT PRIMARY KEY REFERENCES participants(id), "
                   f"holder TEXT NOT NULL, {', '.join(columns)})")
        row = (holder["participant_id"], hashlib.sha256(PROCESS.encode()).hexdigest(),
               *(h.now if column.startswith("renewed_at") else 1 for column in columns))
        db.execute(f"INSERT INTO participant_leases VALUES ({','.join('?' * len(row))})", row)
    h.service.start()
    with h.service.store.transaction(write=False) as db:
        assert [column["name"] for column in db.execute("PRAGMA table_info(participant_leases)")] == [
            "participant_id", "relayed", "holder", "generation"]
        assert db.execute("SELECT COUNT(*) FROM participant_leases").fetchone()[0] == 0
    with _through(h, PROCESS):
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    _renewed_until(h, h.now + 1200)
    assert _status(h, holder) == ("active", None)


def test_a_renewal_counts_only_for_the_coordinator_that_is_running(h):
    _held_through(h)
    h.service.close()
    stopped = h.service.renew_lease(PROCESS)
    assert (stopped["status"], stopped["error"]) == ("error", "store_unavailable"), stopped
    h.service.start()
    # The grant is in the journal and names a generation that a start leaves alone, so it still counts.
    assert h.service.renew_lease(PROCESS)["renewed"] == 1


# A coordinator start suspects nobody and gives every active participant a window to reconnect
# (#901). A model that waits inside one tool call cannot use it, but its session process lives on
# through the restart, and its next renewal can.


def test_a_renewal_alone_brings_a_participant_through_a_restart(h):
    """The only thing that reaches the coordinator after the restart is the renewal."""
    holder, start = _held_through(h)
    claims = h.read()["claims"]
    _renewed_until(h, start + 2 * WINDOW)  # past its unit's window: only the lease keeps it live
    deadline = _restart(h, down=60)
    assert _state(h, holder) == ("active", None, h.service.epoch - 1)
    h.now = deadline
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    # Confirmed in the new epoch with everything it had, although its model made no call.
    assert _state(h, holder) == ("active", None, h.service.epoch)
    confirmed = _participant(h, holder)
    assert (confirmed["generation"], confirmed["last_seen"]) == (1, start)
    assert h.read()["claims"] == claims
    last = _renewed_until(h, deadline + 600)
    # Its process stops: what follows is an ordinary lapse and not a missed reconnection.
    h.now = last + HEARTBEAT_DEADLINE_SECONDS
    assert _state(h, holder) == ("active", None, h.service.epoch)
    h.now += 1
    assert _state(h, holder) == ("suspect", "heartbeat_overdue", h.service.epoch)


def test_an_idle_participant_that_only_a_renewal_confirmed_comes_back_by_its_own_next_call(h):
    with _through(h, PROCESS):
        idle, _ = _idle_after_a_unit(h)
    _restart(h, down=600)
    assert h.service.renew_lease(PROCESS)["renewed"] == 1
    h.now += HEARTBEAT_DEADLINE_SECONDS + 1
    assert _state(h, idle) == ("suspect", "heartbeat_overdue", h.service.epoch)
    # A lapse of this epoch with nothing held is a pause (#620). Unconfirmed, it would need a recover.
    assert h.acquire(idle, resource("next.py"))["status"] == "ok"
    assert (idle["generation"], _state(h, idle)) == (2, ("active", None, h.service.epoch))


@pytest.mark.parametrize("process_is_back", [True, False])
@pytest.mark.parametrize("ran_out", ["during the outage", "before the stop"])
def test_a_start_gives_its_window_to_a_participant_whose_lease_ran_out(h, ran_out, process_is_back):
    """The journal holds neither the time of the stop nor the length of the absence, so both look alike."""
    holder, start = _held_through(h)
    last = _renewed_until(h, start + 2 * WINDOW)
    if ran_out == "before the stop":
        # The process renews no more, and no call records the lapse while the coordinator still serves.
        h.now = last + 2 * HEARTBEAT_DEADLINE_SECONDS
    deadline = _restart(h, down=600)
    # The first reconciliation after the start finds a lease that ended long ago and suspects nobody.
    assert _state(h, holder) == ("active", None, h.service.epoch - 1)
    h.now = deadline
    assert _state(h, holder) == ("active", None, h.service.epoch - 1)
    assert not h.read()["claims"][0]["quarantined"]
    if process_is_back:
        assert h.service.renew_lease(PROCESS)["renewed"] == 1
        _renewed_until(h, deadline + 600)
        assert _state(h, holder) == ("active", None, h.service.epoch)
        assert not h.read()["claims"][0]["quarantined"]
    else:
        h.now = deadline + 1
        assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
        assert _state(h, holder) == ("suspect", "coordinator_restart", h.service.epoch - 1)
        assert h.read()["claims"][0]["quarantined"]


def test_a_renewal_does_not_confirm_a_participant_it_may_not_carry(h):
    allowance = _allowance(UNKNOWN_REVIEWER)
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    with _through(h, PROCESS):
        holder, idle = h.register("holder", scope=[allowance]), h.register("idle")
        assert h.acquire(holder, allowance, checkpoint=short)["status"] == "ok"
    other = h.register("other", scope=[allowance])
    deadline = _restart(h, down=600)
    h.now = deadline
    answer = h.service.renew_lease(PROCESS)
    assert (answer["renewed"], answer["renew_for"]) == (1, 0), answer
    assert _state(h, idle) == ("active", None, h.service.epoch)
    assert _state(h, holder) == ("active", None, h.service.epoch - 1)
    assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
    assert h.acquire(other, allowance)["error"] == "claim_conflict"
    # Its own call never came: it missed its reconnection, and the reviewer frees as with no process.
    h.now = deadline + 1
    assert _state(h, holder) == ("suspect", "coordinator_restart", h.service.epoch - 1)
    assert h.acquire(other, allowance)["status"] == "ok"


def test_a_restart_does_not_move_the_absolute_ttl(h):
    holder, start = _held_through(h)
    _renewed_until(h, start + LEASE_TTL_SECONDS - 60)
    deadline = _restart(h)
    assert deadline == start + LEASE_TTL_SECONDS + 60
    # The bound counted from the participant's own last call runs out inside the window. From then
    # on a renewal gives it no time and says nothing for it, so it does not confirm it either.
    h.now = start + LEASE_TTL_SECONDS
    answer = h.service.renew_lease(PROCESS)
    assert (answer["renewed"], answer["live_for"]) == (0, 60), answer
    assert _state(h, holder) == ("active", None, h.service.epoch - 1)
    h.now = deadline
    answer = h.service.renew_lease(PROCESS)
    assert (answer["renewed"], answer["live_for"]) == (0, 0), answer
    h.now = deadline + 1
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    assert _state(h, holder) == ("suspect", "coordinator_restart", h.service.epoch - 1)


def test_a_renewal_does_not_bring_back_a_participant_that_was_suspect_before_the_start(h):
    holder, start = _held_through(h)
    h.now = start + WINDOW + 1
    assert _state(h, holder) == ("suspect", "heartbeat_overdue", h.service.epoch)
    _restart(h)
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    assert _state(h, holder) == ("suspect", "heartbeat_overdue", h.service.epoch - 1)


@pytest.mark.parametrize("holds", [True, False])
def test_a_renewal_does_not_extend_a_participant_that_ended_while_its_time_still_runs(h, holds):
    with _through(h, PROCESS):
        ended = h.register("ended")
        if holds:
            assert h.acquire(ended)["status"] == "ok"
        assert h.apply(ended, {"kind": "cancel", "reason": "task ended"})["status"] == "ok"
    # Suspected at once while it holds a claim, otherwise cancelled. Its last call is seconds old, so
    # its deadline alone would let the process carry it for another hour.
    h.now += LEASE_RENEW_SECONDS
    assert h.service.renew_lease(PROCESS)["error"] == "unauthorized_actor"
    assert _participant(h, ended)["status"] == ("suspect" if holds else "cancelled")


def test_an_own_call_after_a_restart_confirms_its_participant_and_the_lease_goes_on(h):
    holder, _ = _held_through(h)
    _restart(h, down=600)
    # The call names no process. The start left the generation alone, so the grant still counts.
    assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    assert _state(h, holder) == ("active", None, h.service.epoch)
    _renewed_until(h, h.now + 1200)
    assert _state(h, holder) == ("active", None, h.service.epoch)


def test_a_renewal_makes_the_new_owner_of_a_handoff_eligible_after_a_restart(h):
    """A new owner that waits for the claim by polling refreshes nothing; its session process speaks for it."""
    with _through(h, PROCESS):
        old, new, action = _pending_handoff(h)
    _restart(h, down=600)
    assert h.apply(old, action)["error"] == "stale_generation"
    assert h.service.renew_lease(PROCESS)["renewed"] == 2
    assert h.apply(old, action)["status"] == "ok"
    assert [claim["participant_id"] for claim in h.read()["claims"]] == [new["participant_id"]]


@pytest.mark.parametrize("renewed_after", [LEASE_TTL_SECONDS - 10, LEASE_TTL_SECONDS, LEASE_TTL_SECONDS + 1],
                         ids=["before the bound", "at the bound", "past the bound"])
def test_a_new_owner_silent_past_the_bound_is_handed_no_claim_after_a_restart(h, renewed_after):
    """The window of the start alone keeps it live then, and the claim would go into quarantine when that closes."""
    with _through(h, PROCESS):
        old, new, action = _pending_handoff(h)
    start = h.now
    _renewed_until(h, start + LEASE_TTL_SECONDS - 30)
    h.now += 5
    deadline = _restart(h, down=5)
    assert deadline > start + LEASE_TTL_SECONDS + 60
    h.now = start + renewed_after
    # Before the bound its process still speaks for it. A second later that no longer counts.
    assert h.service.renew_lease(PROCESS)["renewed"] == (2 if renewed_after < LEASE_TTL_SECONDS else 0)
    h.now = start + LEASE_TTL_SECONDS + 10
    assert _status(h, new) == ("active", None)
    refused = h.apply(old, action)
    assert (refused["error"], refused["participant_id"]) == ("stale_generation", new["participant_id"]), refused
    (claim,) = h.read()["claims"]
    assert (claim["participant_id"], claim["quarantined"]) == (old["participant_id"], False)
    # The new owner's own call shows that its session is there, and the same handoff goes through.
    assert h.apply(new, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(old, action)["status"] == "ok"
    assert [claim["participant_id"] for claim in h.read()["claims"]] == [new["participant_id"]]


@pytest.mark.parametrize("new_owner", ["takes a file", "takes an allowance", "waits with a declared next unit",
                                       "has been silent for an hour", "has no session process", "recovered without its process"])
def test_a_refused_handoff_names_a_renewal_only_where_one_can_confirm_the_new_owner(h, new_owner):
    """An old owner that waits for a renewal that cannot come or cannot count waits until the window closes."""
    handed, parties = _allowance(UNKNOWN_REVIEWER) if new_owner == "takes an allowance" else resource(), None
    if new_owner == "recovered without its process":  # whose grant was for the execution that ended
        with _through(h, PROCESS):
            parties = h.register("old"), h.register("new")
        assert h.recover(parties[1])["status"] == "ok"
    with _through(h, None if new_owner in ("has no session process", "recovered without its process") else PROCESS):
        old, new, action = _pending_handoff(h, handed, parties)
        if new_owner == "waits with a declared next unit":
            assert h.apply(new, _intent([resource("next.py")]))["status"] == "ok"
    if new_owner == "has been silent for an hour":
        _renewed_until(h, h.now + LEASE_TTL_SECONDS)
    _restart(h, down=60)
    refused = h.apply(old, action)
    assert (refused["error"], refused["participant_id"]) == ("stale_generation", new["participant_id"]), refused
    helps = new_owner == "takes a file"
    assert (", or a renewal of its lease by its session process." in refused["message"]) is helps, refused["message"]
    assert (": no renewal of its lease does, because it " in refused["message"]) is not helps, refused["message"]
    # The message is right about it: what the process sends next clears the refusal only in that one case.
    h.service.renew_lease(PROCESS)
    assert (h.apply(old, action)["status"] == "ok") is helps
    if not helps:
        assert h.apply(new, {"kind": "heartbeat"})["status"] == "ok"
        assert h.apply(old, action)["status"] == "ok"


@pytest.mark.parametrize("suspected", [False, True])
def test_a_start_cuts_the_times_that_a_clock_ahead_wrote(h, suspected):
    """The clock ran an hour ahead while the holder called and is right again at the start (#900)."""
    allowance = _allowance(UNKNOWN_REVIEWER)
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    h.now = 10_000.0
    holder, other = h.register("holder", scope=[allowance]), h.register("other", scope=[allowance])
    assert h.acquire(holder, allowance, checkpoint=short)["status"] == "ok"
    if suspected:
        assert h.apply(holder, {"kind": "cancel", "reason": "stop the round"})["cancel_pending"]
    _restart(h, down=-3600)
    start = h.now
    # The holder is gone. Its last call and its unit's window are dated an hour after this start; kept
    # as they are, they would hold the allowance for that hour. Cut, they hold it for no longer than
    # the longest unit acquired just before the stop would.
    for at in (100, 200, WINDOW):
        h.now = start + at
        assert h.apply(other, {"kind": "heartbeat"})["status"] == "ok"
        assert h.acquire(other, allowance)["error"] == "claim_conflict"
    h.now = start + WINDOW + 1
    assert _status(h, holder) == ("suspect", "cancel_requested" if suspected else "coordinator_restart")
    assert h.acquire(other, allowance)["status"] == "ok"

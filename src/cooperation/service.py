"""Transactional coordination for consenting local participants, never a shell fence."""
from dataclasses import asdict
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import uuid

from .identity import CooperationIdentity, IdentityError, normalize_resource
from .models import MAX_CHECKPOINT_INTERVAL_SECONDS, MAX_ITEMS, PROTOCOL, EventEnvelope, ApplyResponse
from .policy import resources_conflict, find_cycle, cyclic_components, ordered_ready, effective_priorities
from .quota import ACCESS as EXTERNAL_QUOTA_ACCESS, RESOURCE_TYPE as EXTERNAL_QUOTA
from .store import AdministrationLock, CooperationError, Store, bodies, canonical
from src.daemon.state import private_dir

#: Soft-stale liveness threshold after a participant's last successful call;
#: the work unit it acquired can extend it, see ``_live_until``.
HEARTBEAT_DEADLINE_SECONDS = 120
#: How long a session process can keep a participant live with no call from
#: the participant itself (#900): each renewal extends liveness by the
#: heartbeat deadline, never past this long after the participant's last
#: refreshing call. A live process says nothing about its model, so without
#: the bound a session left open and idle would hold its claims as live for
#: good. The bound has to cover a session waiting inside one tool call, where
#: no call is possible: a wait of 28 minutes for an approval was recorded on
#: 2026-12-12, and gaps of up to 44 minutes between one live session's own
#: journal actions on 2026-11-26. A shorter value suspects such a session in
#: the middle of its write; a longer one keeps a hung session's file claims
#: and agreements live for longer. An external allowance and a ready-queue
#: place are never carried by a renewal at all (``_vouched``). The bridges go
#: on asking an absent coordinator for as long, so ``LEASE_UNANSWERED_FOR`` in
#: bridge/stdio.py and ``LEASE_UNANSWERED_MS`` in bridge/stdio.mjs follow it.
LEASE_TTL_SECONDS = 3600
#: What a renewal names as the time to the next one: a quarter of the deadline.
#: A bridge waits at most that long after each answer, counting from when it
#: sent the renewal, and up to 10 seconds for one, so two renewals in a row can
#: be lost and the third still arrives in time.
LEASE_RENEW_SECONDS = HEARTBEAT_DEADLINE_SECONDS // 4
#: The shortest time to the next renewal an answer names. When a live
#: participant that the answer did not extend has less than two intervals left,
#: the answer names half of that instead, so the process asks again before its
#: time is over, also when what kept it from being vouched for ends late in it.
LEASE_RENEW_MIN_SECONDS = 1
#: A lease key as a session process sends it: URL-safe text of at least 32
#: characters, which 24 random bytes encode to; the bridges send 43.
LEASE_KEY = re.compile(r"[A-Za-z0-9_-]{32,128}")
#: A client reads an allowance response's own time, whose clock is not this
#: coordinator's. Skew is tolerated; a date beyond it is refused, because a
#: future observation would hold the reviewer until that date for everyone.
OBSERVATION_SKEW_SECONDS = 300
#: How long after a coordinator start a participant that was active before it
#: may stay silent before it is suspected (#901). It is the silence a live
#: participant is allowed anyway, counted from the start: the time the
#: coordinator was away is not the participant's silence. A value of its own,
#: equal to the heartbeat deadline today: the documents state it as a number,
#: and retuning the heartbeat must not move it unnoticed.
RECONNECT_WINDOW_SECONDS = 120
#: Agreement states that bind nobody any more.
TERMINAL_AGREEMENT_STATES = frozenset({"completed", "cancelled", "expired", "rejected", "superseded"})
#: Agreement states in which an agreement keeps the resources it assigns for
#: the owners it names. A proposal keeps nothing yet: it can name participants
#: that never agreed to it.
ASSIGNING_AGREEMENT_STATES = frozenset({"committed", "active", "checkpointed", "suspended"})
#: Actions on the caller's own work unit. Their ``expected_revision`` is
#: checked against the journal events that concern the caller, not against
#: every write to the journal (#797); every other action keeps the exact check.
OWN_UNIT_KINDS = frozenset({"acquire", "heartbeat", "checkpoint", "release"})
#: How many revisions an own-unit action's ``expected_revision`` may lag the
#: journal. Each event moves the revision by one, so this also bounds the
#: events one call reads; an older revision is refused as before.
STALE_REVISION_WINDOW = 256
#: What the refusal of the revision check tells the caller (#797). A refused
#: call writes nothing, stores no receipt and refreshes no liveness, so its
#: retry may reuse the operation_id. The retry needs a read: the refusal
#: proves the journal moved, not that the action still holds, and its revision
#: is read after this call's own reconciliation, which the refusal rolls back.
STALE_REVISION_RETRY = (
    "Nothing was written and no receipt was stored. Read again, check the action against what the read "
    "returns, and resend it with that read's revision; the same operation_id may be reused. Do not resend "
    "the revision field of this refusal: it can count reconciliation that this refused call rolled back. "
    "A refused call refreshes no liveness, so a participant that holds claims keeps sending its own "
    "heartbeat while it retries.")
#: What a successful registration tells the new participant. Its liveness
#: follows the model's own calls, and no call can be made while one tool runs
#: or while the session waits for its background workers, so the order a claim
#: holder keeps is stated here, where every participant meets it when it
#: registers (#539). A reviewer allowance keeps its own order
#: (docs/agent-cooperation/runtime.md, "Shared external allowances").
REGISTER_GUIDANCE = (
    "Keep capability private. Read agents-core://cooperation/schema before constructing actions. "
    "Read cooperation_read before acquire to inspect active claims and current revision. "
    "Claims reserve metadata only; check ownership before each bounded work unit. Never infer consent from expiry. "
    "For a claim on files or an integration target, hold it only for the write: compose, test and wait for "
    "workers, reviews or builds outside it. "
    "Send acquire alone and write only after it returns ok; a write sent beside a refused acquire runs unclaimed. "
    "Once it returns ok, re-read what you will write, since it may have changed while you composed. "
    "Finish the write and record a checkpoint with release_ready true before the checkpoint_due that acquire "
    "returns, then release; release rather than hold such a claim across any longer wait. "
    "An external_quota claim instead stays held until the reviewer's round it pays for has settled or its pause "
    "is published; a heartbeat's checkpoint_required does not end that hold. Past its checkpoint_due a holder "
    "stays live only while its last refreshing call is under 120 seconds old: make one within the 120 seconds "
    "before checkpoint_due, then at least every 120 seconds, and run no tool and no wait that would delay the next "
    "one. "
    "A refreshing call is an accepted cooperation_apply action for yourself, such as heartbeat, or one you relay "
    "for a child, or an accepted "
    "cooperation_send, cooperation_ack or cooperation_request_update; cooperation_read, cooperation_receive, "
    "cooperation_request_status and cooperation_wait refresh nothing. "
    "A cooperation_apply retry under the same operation_id, answered from its stored receipt, refreshes nothing, "
    "while a retried send, ack or request update does: after a lost heartbeat response, retry it under the same "
    "operation_id; once that answers ok, count the 120 seconds from when you first sent it, until then from your "
    "refreshing call before it, and make a fresh heartbeat with a new operation_id before they run out. "
    "If that ok comes only after those 120 seconds have run out, it proves nothing: you may already be suspected "
    "and another session may hold what you claimed, so use nothing under the claim, read a snapshot, and if it "
    "shows you suspected, recover, then acquire again. "
    "Keep a generation for each participant you act for, since a revival or a recover starts a new generation, "
    "and take it only from a response about that participant: an ok response or a stale_generation without a "
    "participant_id carries its subject's, the child's for a relayed call, and a stale_generation naming a "
    "participant_id carries that participant's. "
    "Take the revision from the latest response that carries one; when a response lacks a value you need, read a "
    "snapshot before you retry. "
    "Your next action revives a lapse only when you hold nothing and your last checkpoint is release-ready; "
    "otherwise recover, then acquire again, before any further write."
)
#: The refusal of a caller whose participant_id this repository's journal does
#: not hold (#797). A journal that was reset, or the journal of another
#: coordinator, holds none of an earlier registration's participants, and the
#: bare refusal did not tell that apart from a wrong capability, which keeps
#: it. The same words serve an identifier nobody holds and one of another
#: repository, so they say nothing about participants elsewhere.
UNKNOWN_REGISTRATION = (
    "This repository's journal holds no participant with the ID this call authenticates as (its participant_id, "
    "or the parent_id of a child's registration); nothing was stored. Send the participant_id and capability "
    "that cooperation_register returned for this repository_id. One registered in another repository still holds "
    "there: send it with that repository's repository_id and its checkout as workspace; a child is registered with "
    "a checkout_path in its parent's repository, or as an independent root when it works in another clone. One "
    "registered at another "
    "coordinator, or in this journal before it was reset, is void here together with its capability, generation "
    "and revision: register again and use only the new answer's values. A child does not register itself: it "
    "reports this refusal to its parent, which registers again first when its own identifiers are void and then "
    "registers the child.")
#: The refusal of a participant whose capability was cleared: the retirement
#: of an unused registration and the owner's cleanup keep the row and clear its
#: verifier, so no capability authenticates it again (#797). The roster already
#: lists it as cancelled with the reason, so the message adds nothing to it.
#: Both keep its task attempt bound, so a new registration needs another
#: attempt_id.
ENDED_REGISTRATION = (
    "This participant's registration has ended and no capability authenticates it any more: the journal retired "
    "it as unused, or the owner's cleanup ended it, and cooperation_read lists it as cancelled with the reason. "
    "Nothing was stored. Register a fresh attempt, under a new attempt_id since this task attempt stays bound to "
    "the ended participant, and use only the new answer's values. A child whose own registration ended does not "
    "register itself: it reports this refusal to its parent, which sends the child's registration again under a "
    "fresh attempt_id. When this call is a child's registration that "
    "names the ended participant as parent_id, the parent registers a fresh attempt, sends the child's registration "
    "again with that answer's participant_id and capability as parent_id and parent_capability, and gives the "
    "child only the participant_id and capability the child's registration returns, never its own.")
#: The refusal of a read whose repository this journal holds no registration
#: in (#797): nobody registered there yet, or the journal was reset, which also
#: voids every identifier of an earlier registration there.
UNREGISTERED_REPOSITORY = (
    "This coordinator's journal holds no registration in this repository: nobody has registered here, or the "
    "journal was reset. An earlier registration's participant_id, capability, generation and revision are void "
    "here: register, then read. A child does not register itself: it reports this refusal to its parent, which "
    "registers again first when its own identifiers are void and then registers the child.")

#: The refusal of a handoff to a new owner that a coordinator start left
#: unconfirmed (#901). The participant it names is live, so the remedy differs
#: from that of every other ``stale_generation`` that names one: the new owner
#: has to act, and a recover would void its acceptance of the checkpoint. One
#: that waits for the claim by reading and polling refreshes nothing, so the
#: message says which calls count. ``renewal`` is one of the two clauses below:
#: an old owner that waits for a renewal waits until the window closes when
#: none can confirm that new owner, so the message names one only where one can.
NEW_OWNER_UNCONFIRMED = (
    "The new owner has not been confirmed since the coordinator restarted, or only by a renewal that no longer "
    "counts, and nothing was handed off. Only a new accepted call that refreshes its liveness confirms it{renewal}. "
    "Such a call is a cooperation_apply action of its own or relayed for it, for example a heartbeat with a new "
    "operation_id, or a cooperation_send, a cooperation_ack or a cooperation_request_update. A read, an inbox poll, a "
    "request-status read, a wait and a retry answered from its stored receipt do not count, and its recover would "
    "void its acceptance. Repeat the handoff once it is confirmed.")
RENEWAL_CONFIRMS = ", or a renewal of its lease by its session process"
NO_RENEWAL_CONFIRMS = (
    ": no renewal of its lease does, because it holds or is assigned an external allowance, only waits with a declared "
    f"next unit, made no such call for {LEASE_TTL_SECONDS} seconds or has no session process that holds its lease")


def _acquire_guidance(claims: list[dict], revision: int) -> str:
    """Short post-acquire next-step guidance naming the exact claim revision for release/handoff."""
    if any(claim.get("resource", {}).get("resource_type") == EXTERNAL_QUOTA for claim in claims):
        return (
            f"Acquired at revision {revision}. Keep this external_quota claim held until the "
            "reviewer round settles or its pause is published, then release with "
            f"claims=[{{claim_id, expected_revision: {revision}}}] (object form, not bare IDs)."
        )
    return (
        f"Acquired at revision {revision}. Hold only for the bounded write; record a "
        "release_ready checkpoint before checkpoint_due, then release with "
        f"claims=[{{claim_id, expected_revision: {revision}}}] (object form, not bare IDs)."
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _dict(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else dict(value)


def _task(participant):
    return participant["task_id"] + "/" + participant["attempt_id"]


def lease_holder(lease):
    """How the journal names the session process that sent ``lease``: the key's digest.

    ``None`` for a call that carried no usable key, as from a client that
    connects without a session process of its own, which binds and renews
    nothing.
    """
    if not isinstance(lease, str) or not LEASE_KEY.fullmatch(lease):
        return None
    return hashlib.sha256(lease.encode()).hexdigest()


def _lapsed_allowance(holder, claim, now, windows):
    """Whether a quarantined external-allowance claim no longer excludes others.

    Silence never transfers ownership of a file, because the dead holder's edits
    are still in the checkout. An external allowance holds nothing locally: a
    session that died mid-round leaves only its claim behind, so one crash would
    otherwise freeze that reviewer for every other session. A quarantine with a
    live heartbeat still excludes: that holder may have just spent the budget.
    """
    return (claim["resource"]["resource_type"] == EXTERNAL_QUOTA and claim["quarantined"]
            and _lapsed_holder(holder, now, windows))


def _published_next_free(holder, resource_key):
    """The latest next free time the holder published for this allowance.

    Read from the participant, not from its checkpoint: the next work unit
    clears the checkpoint while the reviewer is still paused.
    """
    published = [observation["next_free_at"] for observation in holder.get("external_quota", ())
                 if observation["resource_key"] == resource_key and observation["kind"] == "paused"
                 and observation["next_free_at"] is not None]
    return max(published) if published else None


def _live_until(participant, windows):
    """The time after which a participant that has not called again is suspected.

    Silence is tolerated for ``HEARTBEAT_DEADLINE_SECONDS`` after the last
    successful call, and at least until the ``checkpoint_due`` of the work unit
    the participant last acquired or was handed, which ``windows`` maps from
    its participant ID: ``acquire`` advertises that time, so a checkpoint,
    release or next acquire before it is never refused for silence (#628).
    Releasing early keeps that time, so finishing sooner never shortens
    liveness; recovery ends the unit and clears it. A unit's window is its
    ``max_interval_seconds``, at most 300 seconds, counted from the
    participant's own call (the acquire, or for a handoff its last call before
    it), so a participant that stops calling is suspected at most 300 seconds
    after its last successful call and never sooner than 120. A relayed call is
    the relaying parent's own call too: it refreshes the parent's
    ``last_seen``, and a relayed acquire's window covers the parent (#782).
    Two things move that window later for a participant that does not call. A
    renewal by its session process does, up to ``LEASE_TTL_SECONDS`` after its
    last successful call (``CooperationService.renew_lease``, #900), and a
    coordinator start does for every participant it finds active, to its
    reconnection deadline (``CooperationService.start``, #901), however long
    ago that participant called. All of them write the same row
    (``CooperationService._extend_window``), so this is the one place that
    decides how long silence is tolerated.
    """
    deadline = participant["last_seen"] + HEARTBEAT_DEADLINE_SECONDS
    due = windows.get(participant["participant_id"])
    return deadline if due is None else max(deadline, due)


def _lapsed_holder(holder, now, windows):
    """Whether this holder has gone quiet past its liveness deadline."""
    return now > _live_until(holder, windows)


def _renewable_until(participant):
    """The time from which a renewal says nothing more for a participant that has not called again (``LEASE_TTL_SECONDS``)."""
    return participant["last_seen"] + LEASE_TTL_SECONDS


def _stale_assignment(holder, resource, agreement, now, windows):
    """Whether an agreement's allowance assignment still excludes other sessions.

    The same rule as for its claim, in the places that read an agreement's
    assignments: a file assignment keeps blocking, because the dead holder's
    edits are still in the checkout.

    An allowance stops excluding while its owner's heartbeat has lapsed, and
    also once that owner has moved on to a new generation. Recovery advances
    the generation and deliberately leaves prior agreements behind, so without
    the second rule a recovered holder and the session that took the allowance
    while it was away would block each other for good: the holder cannot
    acquire through its suspended agreement, and the other session is refused
    by that agreement's assignment as soon as a heartbeat refreshes it.
    """
    if resource["resource_type"] != EXTERNAL_QUOTA or holder is None:
        return False
    if _lapsed_holder(holder, now, windows):
        return True
    return _left_by_recovery(holder, agreement)


def _left_by_recovery(party, agreement):
    """Whether ``agreement`` binds an earlier generation of ``party``, which has recovered since."""
    bound = next((binding["generation"] for binding in agreement["task_bindings"]
                  if binding["participant_id"] == party["participant_id"]), None)
    return bound is not None and bound != party["generation"]


def _names_allowance(resource, keys):
    """Whether a resource is one of the requested external allowances."""
    return resource["resource_type"] == "external_quota" and resource["resource_key"] in keys


def _observations_of(record, keys):
    return [observation for observation in (record or {}).get("external_quota", ())
            if observation["resource_key"] in keys]


def _narrowed(participant, keys):
    """A participant's copy whose observations, its last checkpoint's included, name only the keys."""
    copy = {**participant, "external_quota": _observations_of(participant, keys)}
    if participant.get("checkpoint"):
        copy["checkpoint"] = {**participant["checkpoint"], "external_quota": _observations_of(participant["checkpoint"], keys)}
    return copy


def _concerning_allowances(snapshots, keys, now, holders, windows):
    """Narrow a snapshot to what concerns the requested allowances (#697).

    A session about to spend a reviewer's allowance needs who holds the key,
    who waits for it and what the reviewer said last, not every participant
    that ever ran. Finished participants stay in the journal with the
    observations they published, so "every publisher" would grow with each
    finished round. The observations that still matter are a pause whose next
    free time is ahead, since its publisher waits for that window, and the
    newest pause and the newest consumed record of each key, the reviewer's
    last word. The snapshot keeps the claims on the keys; the participants
    that hold one, the live ones that declared one as their next unit and the
    publishers of those observations, each with all its observations of the
    keys; the agreements still open and the ready entries of those
    participants that name one. Artifacts and dependencies never concern an
    allowance.

    Each claim carries ``live``: whether it still excludes other sessions at
    ``now``, the snapshot time, as conflict detection decides it
    (``_lapsed_allowance``). A suspicion such as a cancel request quarantines a
    claim whose holder may still be live, and such a claim keeps refusing an acquire
    until that holder lapses, so it is the current blocker. Liveness reads the
    holder's last_seen, which an accepted send, delivery acknowledgement or
    request update of a suspected holder, or of its parent relaying for it,
    refreshes without advancing the revision, so ``live`` can change between
    two pages read at one revision. The read therefore returns the claims whole
    on every page rather than paging them, live ones first: the claims on a few
    keys are few, and the blocker cannot be paged away. The participants are
    paged, so their order uses nothing that moves without a revision: newest
    observation of the keys first, then newest registration. Pages read at one
    revision and one snapshot time therefore neither repeat nor skip a
    participant.
    ``holders`` are all the repository's participants, since an ID filter can
    leave a claim's holder out of the snapshot.
    """
    claims = [{**claim, "live": not _lapsed_allowance(holders[claim["participant_id"]], claim, now, windows)}
              for claim in snapshots["claims"] if _names_allowance(claim["resource"], keys)]
    kept = {claim["participant_id"] for claim in claims}
    newest = {}
    for participant in snapshots["participants"]:
        if participant["status"] == "active" and any(_names_allowance(resource, keys) for resource in participant.get("intent", ())):
            kept.add(participant["participant_id"])
        for observation in _observations_of(participant, keys):
            if observation["kind"] == "paused" and observation["next_free_at"] > now:
                kept.add(participant["participant_id"])
            slot = (observation["resource_key"], observation["kind"])
            if slot not in newest or observation["observed_at"] > newest[slot][0]:
                newest[slot] = (observation["observed_at"], participant["participant_id"])
    kept.update(publisher for _, publisher in newest.values())
    claims.sort(key=lambda claim: (not claim["live"], -claim["acquired_at"], claim["claim_id"]))
    participants = [participant for participant in snapshots["participants"] if participant["participant_id"] in kept]
    participants.sort(key=lambda participant: (
        -max((observation["observed_at"] for observation in _observations_of(participant, keys)), default=0.0),
        -participant["created_at"], participant["participant_id"]))
    return {"participants": [_narrowed(participant, keys) for participant in participants],
            "agreements": [agreement for agreement in snapshots["agreements"]
                           if agreement["state"] not in TERMINAL_AGREEMENT_STATES
                           and any(_names_allowance(resource, keys) for resource in agreement["terms"]["resources"])],
            "claims": claims, "artifacts": [], "dependencies": [],
            "ready": [task for task in snapshots["ready"] if task["participant_id"] in kept
                      and any(_names_allowance(resource, keys) for resource in task["resources"])]}


def _error(error):
    details = dict(error.details)
    if len(details.get("cycle", [])) > 50:
        details.update(cycle=details["cycle"][:50], cycle_truncated=True)
    return {"protocol": PROTOCOL, "status": "error", "error": error.code,
            "message": error.message, **details}


class CooperationService:
    """One lifecycle per daemon; connections and transactions are per call.

    ``priority_verifier`` is an owner/host adapter, never request-supplied code.
    Without that adapter, claimed user urgency is an assertion and ranks normal.
    ``heavy_admission`` must consult the existing host execution lease. A journal
    claim alone never starts or admits a process.
    """
    def __init__(self, directory, *, clock=time.time, priority_verifier=None,
                 heavy_admission=None, retention_days=30):
        self.store = Store(directory)
        self.lock = AdministrationLock(directory)
        self.clock = clock
        self.priority_verifier = priority_verifier or (lambda participant, priority: False)
        self.heavy_admission = heavy_admission
        self.retention_seconds = max(30, retention_days) * 86400
        self.started = False
        self.enabled = True
        self.epoch = 0
        from .notifications import MailboxNotifier
        self.mailbox_notifier = MailboxNotifier()

    def start(self):
        if self.started:
            return
        private_dir(self.store.directory)
        self.lock.acquire()
        try:
            self.store.initialize()
            with self.store.transaction() as db:
                row = db.execute("SELECT value FROM metadata WHERE key='epoch'").fetchone()
                self.epoch = int(row[0]) + 1 if row else 1
                db.execute("INSERT OR REPLACE INTO metadata VALUES ('epoch',?)", (str(self.epoch),))
                # A start suspects nobody (#901): the coordinator was away, not
                # the participants. Each one it finds active keeps its claims
                # and agreements and gets a reconnection deadline, written as
                # its liveness window so that every reader of liveness honours
                # it and never cutting a window it already has. Its next new
                # refreshing call confirms it in this epoch (``_refresh``; a
                # mailbox retry answered from its receipt refreshes liveness
                # but confirms nobody), and so does a renewal of its lease by
                # its session process (``renew_lease``): a start leaves the
                # generation alone, so the grant still counts. If it is still
                # unconfirmed when its liveness ends, ``_reconcile`` suspects
                # it as a start used to suspect everyone. A participant that was
                # already suspect stays so, with its own reason. Every start
                # gives the deadline anew, also to a participant that left an
                # earlier start unanswered: the journal cannot tell one that
                # ignored that start from one the coordinator could not be
                # reached by in between, and holding the deadline back would
                # suspect the second kind as a start used to. The price is
                # that a silent participant stays live until the window of
                # the last start closes, however many starts came before it.
                # The deadline also goes to a participant whose time, a lease
                # its session process renewed included, ran out before the
                # stop while no call recorded it: the journal holds neither the
                # stop nor the absence, so it looks like one whose time ran out
                # while nobody could call or renew.
                now = self.clock()
                self._cut_future_times(db, now)
                reconnect_by = now + RECONNECT_WINDOW_SECONDS
                for repo in db.execute("SELECT id FROM repositories").fetchall():
                    windows = self._windows(db, repo[0])
                    for participant in bodies(db, "participants", repo[0]):
                        if participant["status"] == "active":
                            self._extend_window(db, participant, windows, reconnect_by)
            self.started = True
        except BaseException:
            self.lock.close()
            raise

    def close(self):
        self.started = False
        self.mailbox_notifier.notify()
        self.lock.close()

    def send(self, request, identity):
        from .mailbox import Mailbox
        return Mailbox(self).send(request, identity)

    def receive(self, request, identity):
        from .mailbox import Mailbox
        return Mailbox(self).receive(request, identity)

    def ack(self, request, identity):
        from .mailbox import Mailbox
        return Mailbox(self).ack(request, identity)

    def request_status(self, request, identity):
        from .mailbox import Mailbox
        return Mailbox(self).request_status(request, identity)

    def request_update(self, request, identity):
        from .mailbox import Mailbox
        return Mailbox(self).request_update(request, identity)

    async def wait(self, request, identity):
        from .notifications import wait_for_notifications
        return await wait_for_notifications(self, request, identity)

    def _available(self):
        if not self.started:
            raise CooperationError("store_unavailable", "Use the installed coordinator; stdio has no independent authority")

    def _epoch_check(self, db):
        self._available()
        current = db.execute("SELECT value FROM metadata WHERE key='epoch'").fetchone()
        if current is None or int(current[0]) != self.epoch:
            raise CooperationError("store_unavailable", "Coordinator lifecycle changed; reconnect to its current authority")

    def _participant(self, db, repository, identity):
        row = db.execute("SELECT body FROM participants WHERE id=? AND repository_id=?", (identity, repository)).fetchone()
        if not row:
            raise CooperationError("unauthorized_actor")
        return json.loads(row[0])

    def _save_participant(self, db, participant):
        db.execute("UPDATE participants SET body=? WHERE id=?", (canonical(participant), participant["participant_id"]))

    @staticmethod
    def _windows(db, repo):
        """Each participant's liveness window in ``repo``, kept out of its body (see store.WINDOWS_TABLE).

        It is the ``checkpoint_due`` of its work unit or, when later, the
        reconnection deadline a coordinator start gave it (``start``) or the
        time its session process has renewed it to (``renew_lease``).
        A row written for another generation is ignored: an older coordinator
        recovers or cleans up a participant without deleting it.
        """
        rows = db.execute("SELECT w.participant_id, w.generation, w.checkpoint_due, p.body FROM participant_windows w "
                          "JOIN participants p ON p.id = w.participant_id WHERE p.repository_id=?", (repo,)).fetchall()
        return {participant_id: due for participant_id, generation, due, body in rows
                if json.loads(body)["generation"] == generation}

    def _extend_window(self, db, participant, windows, until):
        """Keep a participant live until ``until`` with no call of its own, never cutting the window it has.

        Whatever moves a window, apart from the participant's own ``acquire``,
        goes through here: a unit its parent acquired by relay for a child or
        that was handed to it, a coordinator start (#901) and a renewal by its
        session process (#900). ``windows`` is what ``_windows`` read in this
        transaction, and follows the change.
        """
        held = windows.get(participant["participant_id"])
        if held is None or until > held:
            self._set_window(db, participant, until)
            windows[participant["participant_id"]] = until

    def _cut_future_times(self, db, now):
        """Cut the times that a clock which ran ahead left in the journal to what this start allows (#900).

        Liveness compares stored times with the current one, so once the clock
        is right again, a call or a window dated an hour ahead would keep a
        silent participant live, and its allowance excluded, for that hour. No
        call came after this start, and no window reaches further than that of
        the longest unit acquired just before it. While the clock was right
        nothing in the journal is later than that, so nothing is cut.
        """
        latest = now + MAX_CHECKPOINT_INTERVAL_SECONDS
        db.execute("UPDATE participant_windows SET checkpoint_due=? WHERE checkpoint_due>?", (latest, latest))
        for (body,) in db.execute("SELECT body FROM participants").fetchall():
            participant = json.loads(body)
            if participant["last_seen"] > now:
                participant["last_seen"] = now
                self._save_participant(db, participant)

    @staticmethod
    def _bind_lease(db, holder, participant_id, *, relayed=False):
        """Record the session process that carried an accepted call as a holder of its participant's lease (#900).

        The process of the participant's own latest accepted call holds the
        lease, so a session resumed in a new process moves it with its next
        ``cooperation_apply`` and the process it left can no longer renew it.
        A call that names no process leaves the lease where it was, but only
        for the generation it was granted for: the grant records the
        participant's generation as the call left it, and counts for nothing
        once a recovery or a revival has moved past it (store.LEASES_TABLE).

        ``relayed`` is for a call that the parent made for a child: its
        registration, or an action relayed for it. It shows that the parent's
        process runs and says nothing about the child's, so it binds the
        parent's process beside that one and takes the lease from nobody but
        an earlier process of the parent: a child whose own process still runs
        would otherwise lapse with its parent's. A child that has none, or
        whose process has ended, is carried by its parent's. The child's own
        next call leaves the process it came through as the only holder.
        """
        if holder is None:
            return
        generation = json.loads(db.execute("SELECT body FROM participants WHERE id=?",
                                           (participant_id,)).fetchone()[0])["generation"]
        if not relayed:
            db.execute("DELETE FROM participant_leases WHERE participant_id=?", (participant_id,))
        db.execute("INSERT OR REPLACE INTO participant_leases VALUES (?,?,?,?)", (participant_id, relayed, holder, generation))

    @staticmethod
    def _set_window(db, participant, due):
        if due is None:
            db.execute("DELETE FROM participant_windows WHERE participant_id=?", (participant["participant_id"],))
        else:
            db.execute("INSERT INTO participant_windows VALUES (?,?,?) ON CONFLICT(participant_id) DO UPDATE SET "
                       "generation=excluded.generation, checkpoint_due=excluded.checkpoint_due",
                       (participant["participant_id"], participant["generation"], due))

    def _authenticate(self, db, repository, participant_id, capability, *, allow_terminal=False):
        row = db.execute("SELECT verifier FROM participants WHERE id=? AND repository_id=?", (participant_id, repository)).fetchone()
        if not row:
            # Nothing ever deletes a participant, so only a journal that never
            # held this one answers here. The roster of this repository lists
            # who it holds, so the message discloses nothing beyond it.
            raise CooperationError("unauthorized_actor", UNKNOWN_REGISTRATION)
        if not row[0]:
            raise CooperationError("unauthorized_actor", ENDED_REGISTRATION)
        if not hmac.compare_digest(row[0], hashlib.sha256(capability.encode()).hexdigest()):
            raise CooperationError("unauthorized_actor")
        participant = self._participant(db, repository, participant_id)
        if participant["status"] == "cancelled" and not allow_terminal:
            raise CooperationError("unauthorized_actor")
        return participant

    def _revision(self, db, repository):
        row = db.execute("SELECT revision FROM repositories WHERE id=?", (repository,)).fetchone()
        if not row:
            raise CooperationError("workspace_invalid")
        return row[0]

    def _unconcerned_since(self, db, repo, expected, revision, parties, resources=()):
        """Whether nothing written after revision ``expected`` concerns this call (#797).

        The journal revision moves with every write of every participant, so a
        work-unit action prepared at one revision used to be refused as soon
        as any other session wrote, although nothing it depends on changed.
        What the caller can have missed is a change about itself or about the
        resources it asks for, so an older revision is accepted when no event
        after it

        - names a party (the actor, or the child it relays for) as actor or
          subject, names an agreement a party is required in, or names
          another required participant of such an agreement;
        - is a checkpoint carrying an artifact that such a participant's task
          attempt consumes: a changed artifact suspects its running consumer
          attempt and suspends that consumer's agreements without an event of
          their own;
        - is, for an acquire, an acquire or handoff whose stored result claims
          a resource that conflicts with the requested ones: the checks at the
          call see a peer's claim only while it is held, so a peer's whole
          unit on the same file can fall between the caller's read and its
          call;
        - is, for an acquire of an external allowance, a checkpoint that
          published an observation of it: a pause or a review spent is what
          the caller reads for before it asks, and no claim shows either.

        A registration moves the revision without an event and concerns only
        the new participant. The exact check stays when the revision is ahead
        of the journal or more than ``STALE_REVISION_WINDOW`` behind it, and
        when events after it may have been collected: ``collect_terminal``
        removes a prefix of the events and records that in ``minimum_cursor``.
        """
        if not revision - STALE_REVISION_WINDOW <= expected < revision:
            return False
        agreements = [agreement for agreement in bodies(db, "agreements", repo)
                      if parties & set(agreement["required_participants"])]
        named = parties.union(*(agreement["required_participants"] for agreement in agreements))
        agreement_ids = {agreement["agreement_id"] for agreement in agreements}
        attempts = {(participant["task_id"], participant["attempt_id"]) for participant in bodies(db, "participants", repo)
                    if participant["participant_id"] in named}
        consumed = {dependency["artifact_id"] for dependency in bodies(db, "dependencies", repo)
                    if (dependency["consumer_task"], dependency["consumer_attempt_id"]) in attempts}
        for (body,) in db.execute("SELECT body FROM events WHERE repository_id=? ORDER BY cursor DESC", (repo,)):
            event = json.loads(body)
            if event["revision"] <= expected:
                return True
            if (event["actor_id"] in named or event["subject_id"] in named or event["agreement_id"] in agreement_ids
                    or self._touches(db, repo, event, consumed, resources)):
                return False
        return db.execute("SELECT minimum_cursor FROM repositories WHERE id=?", (repo,)).fetchone()[0] == 0

    def _touches(self, db, repo, event, consumed, resources):
        """Whether ``event`` carries a consumed artifact, reported on a requested allowance or claimed a conflicting resource.

        What an acquire or a handoff claimed is read from its stored result,
        where the coordinator recorded each claim's resource as it normalized
        it at that call, never from the raw request, which would have to be
        resolved against a checkout that may since have moved or gone. The
        result counts only when it carries this event: retention can collect a
        result while its event stays, and a later call may then reuse the
        operation ID and store its own result under it.
        """
        payload = event["payload"]
        if event["kind"] == "checkpoint":
            observed = {observation["resource_key"] for observation in payload.get("external_quota") or ()}
            return (any(artifact["artifact_id"] in consumed for artifact in payload.get("artifacts") or ())
                    or any(resource["resource_type"] == EXTERNAL_QUOTA and resource["resource_key"] in observed
                           for resource in resources))
        if not resources or event["kind"] not in ("acquire", "handoff"):
            return False
        receipt = db.execute("SELECT body FROM receipts WHERE repository_id=? AND participant_id=? AND operation_id=?",
                             (repo, event["actor_id"], event["operation_id"])).fetchone()
        result = json.loads(receipt[0]) if receipt else None
        if result is None or result["event"]["event_id"] != event["event_id"]:
            return True  # a result that is not this event's counts as a claim on the same resource
        claimed = [claim["resource"] for claim in result.get("claims") or ()]
        return any(resources_conflict(requested, held) for requested in resources for held in claimed)

    def _normalize(self, resources, identity):
        try:
            normalized = [_dict(normalize_resource(_dict(resource), identity)) for resource in resources]
        except IdentityError as error:
            raise CooperationError(error.code, str(error)) from error
        keys = [canonical(resource) for resource in normalized]
        if len(set(keys)) != len(keys):
            raise CooperationError("scope_denied", "Duplicate resources in work unit")
        return normalized

    @staticmethod
    def _within(resource, scope):
        for bound in scope:
            if resource["access"] != "snapshot_read" and resource["access"] != bound["access"]:
                continue
            same = resource["resource_type"] == bound["resource_type"] and resource["resource_key"] == bound["resource_key"]
            subtree = (bound["resource_type"] == "physical_subtree" and resource["resource_type"] in ("physical_file", "physical_subtree")
                       and (resource["resource_key"] == bound["resource_key"] or resource["resource_key"].startswith(bound["resource_key"].rstrip("/") + "/")
                            or (bound["resource_key"].endswith(":.") and resource["resource_key"].startswith(bound["resource_key"][:-1]))))
            if same or subtree:
                return True
        return False

    def _scope(self, resources, participant):
        if any(not self._within(resource, participant["scope"]) for resource in resources):
            raise CooperationError("scope_denied", "A new assignment requires a new prepared attempt")

    def _is_live(self, participant):
        """Whether a participant counts as live, asked only after ``_reconcile`` in the same transaction.

        An active participant from an earlier epoch is one a coordinator start
        left waiting to reconnect (#901). It stays live until its reconnection
        deadline, or 120 seconds after a later mailbox retry answered from its
        receipt, which refreshes liveness without confirming it, and
        ``_reconcile`` has already suspected it when that passed, so the epoch
        is not compared here.
        """
        return participant["status"] == "active"

    def _refresh(self, participant, now):
        """Record an accepted call that a participant, or its relaying parent for it, made at ``now``.

        It refreshes liveness and, for an active participant that a coordinator
        start left waiting to reconnect, confirms it in this epoch (#901): from
        then on its silence is an ordinary lapse again. A suspect participant
        keeps the epoch it has: ``_revive_idle`` reads it to tell a lapse of
        this epoch, which the participant's own next action can end, from an
        earlier one, which only ``recover`` ends. The caller saves the
        participant.
        """
        participant["last_seen"] = now
        self._confirm(participant)

    def _refresh_retried(self, db, participant, now):
        """Record a mailbox operation retried at ``now`` and answered from its stored receipt.

        It refreshes liveness as the original did, but it is no new act, so it
        confirms nobody and cannot make a participant the new owner of a
        handoff. Nor may it do so by moving the bound that a renewal's
        confirmation counts from (``_renewable_until``). Only the window of a
        coordinator start keeps a participant live past that bound, and only a
        renewal can have confirmed one there, so that confirmation ends here
        and the participant waits for a call of its own again. The caller
        saves the participant.
        """
        if (participant["status"] == "active" and now >= _renewable_until(participant)
                and not _lapsed_holder(participant, now, self._windows(db, participant["repository_id"]))):
            participant["service_epoch"] = min(participant["service_epoch"], self.epoch - 1)
        participant["last_seen"] = now

    def _confirm(self, participant):
        """Take an active participant that a coordinator start left waiting to reconnect into this epoch (#901).

        Two things show that its session outlived the restart: a new refreshing
        call (``_refresh``), and a renewal of its lease by its session process
        (``renew_lease``, #900), which must leave ``last_seen`` alone and so
        does only this half. The caller saves the participant.
        """
        if participant["status"] == "active":
            participant["service_epoch"] = self.epoch

    def _live(self, participant):
        if not self._is_live(participant):
            # Whose liveness failed and why: the participant may be a peer bound
            # by an agreement, and only its reason tells a lapsed heartbeat from
            # a restart or a cycle without another read (#628). The reason goes
            # in the message, because a new field would break clients holding
            # the closed error schema they listed before an update.
            message = "Explicit execution/checkpoint reconciliation required"
            if participant.get("reason"):
                message += f": participant suspected ({participant['reason']}); recover restores it"
            raise CooperationError("stale_generation", message, generation=participant["generation"],
                                   service_epoch=self.epoch, participant_id=participant["participant_id"])

    def _idle(self, db, participant, now):
        """Whether a participant's silence can have left nothing to reconcile (#620).

        It holds no claim, quarantined or not, runs nothing, has declared no
        next unit, its last checkpoint is release-ready, and no agreement that
        still binds anyone names it as a party or as an assignment's owner. A
        proposal past its deadline binds nobody even before ``_reconcile``
        records its expiry. Recovery exists for the opposite case, a holder
        that may have died mid-write, and an open agreement keeps its own rules
        for a quiet party.
        """
        checkpoint = participant.get("checkpoint")
        if participant["running"] or participant.get("intent") or not checkpoint or not checkpoint["release_ready"]:
            return False
        repo, identifier = participant["repository_id"], participant["participant_id"]
        if any(claim["participant_id"] == identifier for claim in bodies(db, "claims", repo)):
            return False
        return not any(agreement["state"] not in TERMINAL_AGREEMENT_STATES
                       and not (agreement["state"] == "proposed" and now > agreement["deadline"])
                       and (identifier in agreement["required_participants"]
                            or any(owned["owner"] == identifier for owned in agreement["terms"]["resources"]))
                       for agreement in bodies(db, "agreements", repo))

    def _revive_idle(self, db, participant, now):
        """Let an idle participant's own call renew the liveness its silence lapsed (#620).

        A lapsed heartbeat with nothing held is a pause between work units, not
        an execution that may have died, so this coordinator epoch's suspicion
        for ``heartbeat_overdue`` (or the one about to be recorded) ends with
        the participant's next authenticated action instead of a ``recover``.
        Like a recovery, the revival starts a new generation (``apply``
        advances it after checking the call's ``expected_generation`` against
        the one that lapsed), so a second execution still holding the same
        capability and the old generation is refused and seen, and the journal
        shows the revival as a generation advance without a ``recover``. A
        relayed call revives nobody: it is not the actor's own unit. Returns
        whether it revived the participant.
        """
        if participant["service_epoch"] != self.epoch:
            return False
        if participant["status"] == "suspect":
            if participant.get("reason") != "heartbeat_overdue":
                return False
        elif participant["status"] != "active" or now <= _live_until(participant, self._windows(db, participant["repository_id"])):
            return False
        if not self._idle(db, participant, now):
            return False
        participant.update(status="active", reason=None, last_seen=now)
        self._save_participant(db, participant)
        return True

    def _suspect(self, db, participant, reason):
        changed = participant["status"] != "suspect" or participant.get("reason") != reason
        participant["status"] = "suspect"
        participant["reason"] = reason
        self._save_participant(db, participant)
        repo = participant["repository_id"]
        for claim in bodies(db, "claims", repo):
            if claim["participant_id"] == participant["participant_id"]:
                changed |= not claim["quarantined"]
                claim["quarantined"] = True
                db.execute("UPDATE claims SET body=? WHERE id=?", (canonical(claim), claim["claim_id"]))
        for agreement in bodies(db, "agreements", repo):
            if participant["participant_id"] in agreement["required_participants"] and agreement["state"] in ("committed", "active", "checkpointed"):
                agreement["state"] = "suspended"
                agreement["reason"] = reason
                self._save_agreement(db, repo, agreement)
                changed = True
        return changed

    def _reconciliation_event(self, db, participant, reason, now, agreement=None):
        repo = participant["repository_id"]
        revision = self._revision(db, repo) + 1
        event = {"protocol": PROTOCOL, "event_id": str(uuid.uuid4()), "operation_id": str(uuid.uuid4()),
                 "repository_id": repo, "revision": revision, "actor_id": "coordinator",
                 "subject_id": participant["participant_id"], "task_id": participant["task_id"],
                 "attempt_id": participant["attempt_id"], "generation": participant["generation"],
                 "kind": "reconcile", "agreement_id": agreement["agreement_id"] if agreement else None,
                 "proposal_revision": agreement["proposal_revision"] if agreement else None,
                 "reply_to": None, "created_at": now, "payload": {"kind": "reconcile", "reason": reason}}
        EventEnvelope.model_validate(event)
        db.execute("UPDATE repositories SET revision=? WHERE id=?", (revision, repo))
        db.execute("INSERT INTO events(repository_id,agreement_id,body,created_at) VALUES (?,?,?,?)",
                   (repo, event["agreement_id"], canonical(event), now))

    def _reconcile(self, db, repo, now):
        windows = self._windows(db, repo)
        for participant in bodies(db, "participants", repo):
            if participant["status"] == "active" and now > _live_until(participant, windows):
                # No call and no renewal has confirmed a participant from an
                # earlier epoch since the coordinator started: it did not
                # reconnect (#901).
                reason = "heartbeat_overdue" if participant["service_epoch"] == self.epoch else "coordinator_restart"
                self._suspect(db, participant, reason)
                self._reconciliation_event(db, participant, reason, now)
        for agreement in bodies(db, "agreements", repo):
            if agreement["state"] == "proposed" and now > agreement["deadline"]:
                agreement["state"] = "expired"
                agreement["terminal_at"] = now
                self._save_agreement(db, repo, agreement)
                participant = self._participant(db, repo, agreement["required_participants"][0])
                self._reconciliation_event(db, participant, "proposal_expired", now, agreement)
        cyclic_tasks = {task for component in cyclic_components(self._declared_edges(db, repo)) for task in component}
        for participant in bodies(db, "participants", repo):
            if _task(participant) in cyclic_tasks and participant["status"] != "cancelled":
                if self._suspect(db, participant, "dependency_cycle"):
                    self._reconciliation_event(db, participant, "dependency_cycle", now)

    def register(self, request, identity, *, lease=None):
        try:
            self._available()
            if not self.enabled:
                raise CooperationError("store_unavailable", "New admission is disabled; existing claims are retained")
            data = _dict(request)
            now = self.clock()
            resources = self._normalize(data["scope"], identity)
            with self.store.transaction() as db:
                self._epoch_check(db)
                repo = identity.repository_id
                db.execute("INSERT OR IGNORE INTO repositories(id) VALUES (?)", (repo,))
                self._reconcile(db, repo, now)
                parent_id = data.get("parent_id")
                if parent_id:
                    parent = self._authenticate(db, repo, parent_id, data.get("parent_capability") or "")
                    self._live(parent)
                    if parent["root_task_id"] != data["root_task_id"] or not data.get("contract_revision"):
                        raise CooperationError("scope_denied", "Child needs original contract and root task binding")
                    self._scope(resources, parent)
                    db.execute("INSERT OR IGNORE INTO participant_activity VALUES (?)", (parent_id,))
                elif data.get("parent_capability"):
                    raise CooperationError("unauthorized_actor")
                identifier = str(uuid.uuid4())
                capability = secrets.token_urlsafe(32)
                participant = {key: value for key, value in data.items() if key not in ("parent_capability", "checkout_path", "protocol")}
                participant.update(participant_id=identifier, repository_id=repo, workspace_id=identity.workspace_id,
                                   checkout_id=identity.checkout_id, identity={key: str(value) if key in ("checkout_path", "common_dir") else value for key, value in asdict(identity).items()},
                                   scope=resources, generation=1, service_epoch=self.epoch, status="active",
                                   created_at=now, last_seen=now, ready_since=None, eligible_wait_seconds=0,
                                   ready_sequence=self._revision(db, repo) + 1, base_priority=1, priority_source="default",
                                   intent=[], checkpoint=None, running=False, external_quota=[])
                db.execute("INSERT INTO participants VALUES (?,?,?,?)", (identifier, repo, hashlib.sha256(capability.encode()).hexdigest(), canonical(participant)))
                try:
                    db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)", (repo, data["task_id"], data["attempt_id"], identifier, data.get("contract_revision")))
                except sqlite3.IntegrityError as error:
                    raise CooperationError("scope_denied", "Task attempt already bound; register a fresh attempt") from error
                self._bind_lease(db, lease_holder(lease), identifier, relayed=bool(parent_id))
                db.execute("UPDATE repositories SET revision=revision+1 WHERE id=?", (repo,))
                return {"protocol": PROTOCOL, "status": "ok", "participant_id": identifier,
                        "repository_id": repo, "workspace_id": identity.workspace_id, "checkout_id": identity.checkout_id,
                        "generation": 1, "service_epoch": self.epoch, "capability": capability,
                        "revision": self._revision(db, repo), "communication_mode": data["communication_mode"],
                        "guidance": REGISTER_GUIDANCE}
        except CooperationError as error:
            return _error(error)

    def _agreement(self, db, repo, identifier):
        row = db.execute("SELECT body FROM agreements WHERE repository_id=? AND id=?", (repo, identifier)).fetchone()
        if not row:
            raise CooperationError("scope_denied", "Unknown agreement")
        return json.loads(row[0])

    def _save_agreement(self, db, repo, agreement):
        db.execute("INSERT INTO agreements VALUES (?,?,?) ON CONFLICT(repository_id,id) DO UPDATE SET body=excluded.body",
                   (agreement["agreement_id"], repo, canonical(agreement)))

    def _dependency_records(self, db, repo, *, exclude_agreement=None):
        for row in db.execute("SELECT agreement_id,body FROM dependencies WHERE repository_id=?", (repo,)).fetchall():
            if row[0] is not None:
                if row[0] == exclude_agreement:
                    continue
                agreement = self._agreement(db, repo, row[0])
                if agreement["state"] in ("cancelled", "completed", "expired", "rejected"):
                    continue
            yield json.loads(row[1])

    def _declared_edges(self, db, repo, *, exclude_agreement=None):
        edges = []
        for dep in self._dependency_records(db, repo, exclude_agreement=exclude_agreement):
            producer = self._attempt(db, repo, dep["producer_task"], dep["producer_attempt_id"])
            consumer = self._attempt(db, repo, dep["consumer_task"], dep["consumer_attempt_id"])
            if consumer["status"] != "cancelled":
                edges.append((_task(producer), _task(consumer)))
        return edges

    @staticmethod
    def _cycles(edges):
        edges = list(edges)
        components = cyclic_components(edges)
        membership = {node: index for index, component in enumerate(components) for node in component}
        internal = [[] for _ in components]
        for producer, consumer in edges:
            index = membership.get(producer)
            if index is not None and membership.get(consumer) == index:
                internal[index].append((producer, consumer))
        # One actual witness per component; membership, not this witness, controls quarantine.
        return [find_cycle(component_edges) for component_edges in internal]

    def _dependencies(self, db, repo):
        edges = []
        for dep in self._dependency_records(db, repo):
            producer = self._attempt(db, repo, dep["producer_task"], dep["producer_attempt_id"])
            consumer = self._attempt(db, repo, dep["consumer_task"], dep["consumer_attempt_id"])
            if consumer["status"] == "cancelled":
                continue
            artifact = db.execute("SELECT body FROM artifacts WHERE repository_id=? AND id=?", (repo, dep["artifact_id"])).fetchone()
            artifact = json.loads(artifact[0]) if artifact else None
            matching_producer = artifact and (artifact["producer_task_id"], artifact["producer_attempt_id"]) == (dep["producer_task"], dep["producer_attempt_id"])
            if not matching_producer or not self._accepted(db, repo, dep["artifact_id"], consumer["participant_id"]):
                edges.append((_task(producer), _task(consumer)))
        return edges

    def _wait_clocks(self, db, repo, now, revision):
        blocked = {consumer for _, consumer in self._dependencies(db, repo)}
        for participant in bodies(db, "participants", repo):
            eligible = bool(participant["intent"]) and _task(participant) not in blocked and participant["status"] == "active" and not participant["running"]
            since = participant["ready_since"]
            if not eligible and since is not None:
                participant["eligible_wait_seconds"] += max(0, now - since)
                participant["ready_since"] = None
                self._save_participant(db, participant)
            elif eligible and since is None:
                participant["ready_since"] = now
                participant["ready_sequence"] = revision
                self._save_participant(db, participant)

    def _attempt(self, db, repo, task, attempt):
        row = db.execute("SELECT participant_id FROM attempts WHERE repository_id=? AND task_id=? AND attempt_id=?", (repo, task, attempt)).fetchone()
        if not row:
            raise CooperationError("scope_denied", "Unknown task attempt")
        return self._participant(db, repo, row[0])

    def _accepted(self, db, repo, artifact, consumer):
        row = db.execute("SELECT body FROM acceptances WHERE repository_id=? AND artifact_id=? AND consumer_id=?", (repo, artifact, consumer)).fetchone()
        return bool(row and json.loads(row[0])["decision"] == "accepted")

    def _queue(self, db, repo, now):
        participants = bodies(db, "participants", repo)
        edges = self._dependencies(db, repo)
        blocked = {consumer for _, consumer in edges}
        # Corrupt/legacy cycle state freezes only cycle participants. Removing
        # internal cycle edges here permits ranking unrelated work without
        # removing the persisted gates or admitting their blocked consumers.
        membership = {node: index for index, component in enumerate(cyclic_components(edges)) for node in component}
        edges = [(a, b) for a, b in edges if a not in membership or membership.get(a) != membership.get(b)]
        tasks = []
        for participant in participants:
            ready = _task(participant) not in blocked and participant["status"] == "active"
            # Only eligible, non-running resource wait accumulates age.
            waiting = participant["eligible_wait_seconds"]
            if ready and not participant["running"] and participant["ready_since"] is not None:
                waiting += max(0, now - participant["ready_since"])
            tasks.append({"id": _task(participant), "base_priority": participant["base_priority"],
                          "eligible_wait_seconds": waiting, "ready_sequence": participant["ready_sequence"],
                          "ready": ready, "running": participant["running"], "participant_id": participant["participant_id"],
                          "resources": participant["intent"]})
        ranks = effective_priorities(tasks, edges)
        return [{**task, "effective_priority": ranks[task["id"]]} for task in ordered_ready(tasks, edges)]

    def read(self, request, identity):
        try:
            self._available()
            data = _dict(request)
            repo = data["repository_id"]
            if repo != identity.repository_id:
                raise CooperationError("workspace_invalid")
            with self.store.transaction() as db:
                self._epoch_check(db)
                # Read maintenance and snapshot share the same transaction and cursor.
                if not db.execute("SELECT 1 FROM repositories WHERE id=?", (repo,)).fetchone():
                    raise CooperationError("workspace_invalid", UNREGISTERED_REPOSITORY)
                now = self.clock()
                snapshot_time = now if data.get("snapshot_time") is None else data["snapshot_time"]
                if snapshot_time > now:
                    raise CooperationError("invalid_request", "Snapshot time cannot be in the future")
                self._reconcile(db, repo, now)
                minimum = db.execute("SELECT minimum_cursor FROM repositories WHERE id=?", (repo,)).fetchone()[0]
                cursor = data.get("cursor")
                if cursor is not None and cursor < minimum:
                    raise CooperationError("cursor_expired", "Request a new snapshot without a cursor", minimum_cursor=minimum)
                latest = db.execute("SELECT COALESCE(MAX(cursor),0) FROM events WHERE repository_id=?", (repo,)).fetchone()[0]
                allowances = set(data.get("quota_keys") or ())
                # A read about allowances is a snapshot only: events would be
                # most of its size, so it returns none, leaves the cursor where
                # it was and reports no more events; events are read without it.
                rows = [] if allowances else db.execute(
                    "SELECT cursor,body FROM events WHERE repository_id=? AND cursor>? ORDER BY cursor LIMIT ?",
                    (repo, cursor or 0, data["limit"])).fetchall()
                next_cursor = rows[-1][0] if rows else max(cursor or 0, minimum)
                participants = bodies(db, "participants", repo)
                if data["participant_ids"]:
                    participants = [p for p in participants if p["participant_id"] in data["participant_ids"]]
                if data["task_ids"]:
                    participants = [p for p in participants if p["task_id"] in data["task_ids"]]
                agreements = bodies(db, "agreements", repo)
                if data["agreement_ids"]:
                    agreements = [a for a in agreements if a["agreement_id"] in data["agreement_ids"]]
                # Snapshot pagination is explicit: callers filter narrow participant/task IDs.
                snapshots = {"participants": participants, "agreements": agreements,
                             "claims": bodies(db, "claims", repo), "artifacts": bodies(db, "artifacts", repo),
                             "dependencies": bodies(db, "dependencies", repo), "ready": self._queue(db, repo, snapshot_time)}
                if allowances:
                    holders = {held["participant_id"]: held for held in bodies(db, "participants", repo)}
                    snapshots = _concerning_allowances(snapshots, allowances, snapshot_time, holders,
                                                       self._windows(db, repo))
                counts = {name: len(items) for name, items in snapshots.items()}
                cycles = self._cycles(self._declared_edges(db, repo))
                offset, limit = data.get("offset", 0), data["limit"]
                # A read by allowance returns its claims whole on every page,
                # up to the 100 a response holds, so a claim whose liveness a
                # mail call changed between pages is never paged away (#697).
                whole = {"claims"} if allowances else set()
                more = any(count > offset + limit for name, count in counts.items() if name not in whole)
                cut = any(counts[name] > 100 for name in whole)
                return {"protocol": PROTOCOL, "status": "ok", "repository_id": repo,
                        "revision": self._revision(db, repo), "service_epoch": self.epoch,
                        "minimum_cursor": minimum, "snapshot_cursor": latest, "snapshot_time": snapshot_time,
                        "next_cursor": next_cursor,
                        "has_more_events": bool(rows and rows[-1][0] < latest),
                        **{name: items[:100] if name in whole else items[offset:offset + limit]
                           for name, items in snapshots.items()},
                        "snapshot_counts": counts, "snapshot_truncated": more or cut or offset > 0,
                        "snapshot_offset": offset, "next_snapshot_offset": offset + limit if more else None,
                        "dependency_cycles": [cycle[:50] for cycle in cycles[:100]],
                        "dependency_cycles_count": len(cycles),
                        "dependency_cycles_truncated": len(cycles) > 100 or any(len(cycle) > 50 for cycle in cycles[:100]),
                        "events": [json.loads(row[1]) for row in rows],
                        "limitations": "Metadata only; artifact references do not grant file access or prove execution. Unregistered shell writes are not fenced."}
        except CooperationError as error:
            return _error(error)

    def apply(self, request, identity, *, lease=None):
        try:
            self._available()
            data = _dict(request)
            repo = data["repository_id"]
            if repo != identity.repository_id:
                raise CooperationError("workspace_invalid")
            now = self.clock()
            with self.store.transaction() as db:
                self._epoch_check(db)
                actor = self._authenticate(db, repo, data["participant_id"], data["capability"], allow_terminal=True)
                subject = self._participant(db, repo, data["subject_id"]) if data.get("subject_id") else actor
                if subject is not actor and subject.get("parent_id") != actor["participant_id"]:
                    raise CooperationError("unauthorized_actor", "Parent relay is limited to registered direct children")
                receipt = db.execute("SELECT digest,body FROM receipts WHERE repository_id=? AND participant_id=? AND operation_id=?", (repo, actor["participant_id"], data["operation_id"])).fetchone()
                request_digest = digest(data)
                if receipt:
                    if receipt[0] != request_digest:
                        raise CooperationError("idempotency_conflict")
                    stored = json.loads(receipt[1])
                    if (data["action"]["kind"] == "acquire" and stored.get("status") == "ok"
                            and "guidance" not in stored):
                        return {**stored, "guidance": _acquire_guidance(stored["claims"], stored["revision"])}
                    return stored
                action = data["action"]
                kind = action["kind"]
                # Terminal owners may close abandoned metadata, never resume execution or relay.
                terminal_cancel = (actor["status"] == "cancelled" and subject is actor
                                   and kind == "cancel" and action["agreement_id"] is not None)
                if (actor["status"] == "cancelled" or subject["status"] == "cancelled") and not terminal_cancel:
                    raise CooperationError("unauthorized_actor")
                # Before reconciliation: a reconcile event of the caller's own
                # would move the revision it expects under it. A recover keeps
                # its own path and advances the generation itself.
                revived = subject is actor and kind != "recover" and self._revive_idle(db, actor, now)
                self._reconcile(db, repo, now)
                actor = self._participant(db, repo, actor["participant_id"])
                subject = self._participant(db, repo, subject["participant_id"])
                if data["expected_generation"] != subject["generation"]:
                    raise CooperationError("stale_generation", generation=subject["generation"])
                if revived:
                    # The reviving call was accepted on the generation that
                    # lapsed; every later one needs the new generation, which
                    # the response and the event carry (see _revive_idle).
                    subject["generation"] += 1
                    actor["generation"] = subject["generation"]
                    self._set_window(db, subject, None)
                if terminal_cancel:
                    if subject["running"] or any(c["participant_id"] == subject["participant_id"]
                                                 for c in bodies(db, "claims", repo)):
                        raise CooperationError("scope_denied", "Terminal agreement cleanup requires no running work or held claims")
                elif kind != "recover":
                    self._live(actor)
                    self._live(subject)
                elif subject["participant_id"] != actor["participant_id"]:
                    self._live(actor)
                if not self.enabled and kind not in ("recover", "release", "checkpoint", "cancel"):
                    raise CooperationError("store_unavailable", "Admission disabled; reconcile and release held work")
                revision = self._revision(db, repo)
                # A racing acquisition reports the authoritative physical collision first.
                if kind == "acquire":
                    resources = self._normalize(action["resources"], CooperationIdentity(**subject["identity"]))
                    self._scope(resources, subject)
                    self._claim_conflicts(db, repo, subject, resources, now)
                if data["expected_revision"] != revision and not (
                        kind in OWN_UNIT_KINDS and self._unconcerned_since(
                            db, repo, data["expected_revision"], revision,
                            {actor["participant_id"], subject["participant_id"]},
                            resources if kind == "acquire" else ())):
                    raise CooperationError("stale_revision", STALE_REVISION_RETRY, revision=revision)
                revision += 1
                result = getattr(self, "_" + kind)(db, subject, actor, action, now, revision)
                self._refresh(subject, now)
                self._save_participant(db, subject)
                holder = lease_holder(lease)
                if actor["participant_id"] != subject["participant_id"]:
                    # The relaying parent's model composed this call, so it is
                    # the parent's own act as well, as a relayed send is in the
                    # mailbox: the participant that holds claims stays live (#782).
                    relaying = self._participant(db, repo, actor["participant_id"])
                    self._refresh(relaying, now)
                    self._save_participant(db, relaying)
                    self._bind_lease(db, holder, subject["participant_id"], relayed=True)
                self._bind_lease(db, holder, actor["participant_id"])
                self._wait_clocks(db, repo, now, revision)
                if kind in ("checkpoint", "release", "accept_artifact"):
                    self._complete_agreements(db, repo, now, revision)
                for participant_id in {actor["participant_id"], subject["participant_id"]}:
                    db.execute("INSERT OR IGNORE INTO participant_activity VALUES (?)", (participant_id,))
                db.execute("UPDATE repositories SET revision=? WHERE id=?", (revision, repo))
                event = {"protocol": PROTOCOL, "event_id": str(uuid.uuid4()), "operation_id": data["operation_id"],
                         "repository_id": repo, "revision": revision, "actor_id": actor["participant_id"],
                         "subject_id": subject["participant_id"] if subject["participant_id"] != actor["participant_id"] else None,
                         "task_id": subject["task_id"], "attempt_id": subject["attempt_id"], "generation": subject["generation"],
                         "kind": kind, "agreement_id": action.get("agreement_id"),
                         "proposal_revision": action.get("proposal_revision"), "reply_to": None,
                         "created_at": now, "payload": action}
                EventEnvelope.model_validate(event)
                if len(canonical(event).encode()) > 32768:
                    raise CooperationError("invalid_request", "Event exceeds 32 KiB")
                cursor = db.execute("INSERT INTO events(repository_id,agreement_id,body,created_at) VALUES (?,?,?,?)", (repo, action.get("agreement_id"), canonical(event), now)).lastrowid
                response = {"protocol": PROTOCOL, "status": "ok", "revision": revision,
                            "generation": subject["generation"], "service_epoch": self.epoch,
                            "event": event, "cursor": cursor, **result}
                try:
                    ApplyResponse.model_validate(response)
                except ValueError as error:
                    raise CooperationError("store_unavailable", "Response projection failed; no mutation was committed") from error
                db.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?,?)", (repo, actor["participant_id"], data["operation_id"], request_digest, canonical(response), action.get("agreement_id"), now))
                if kind == "acquire":
                    response = {**response, "guidance": _acquire_guidance(response["claims"], response["revision"])}
                    ApplyResponse.model_validate(response)
                return response
        except CooperationError as error:
            return _error(error)

    def _claim_conflicts(self, db, repo, participant, resources, now):
        holders = {held["participant_id"]: held for held in bodies(db, "participants", repo)}
        windows = self._windows(db, repo)
        for claim in bodies(db, "claims", repo):
            if claim["participant_id"] == participant["participant_id"]:
                continue
            if not any(resources_conflict(resource, claim["resource"]) for resource in resources):
                continue
            holder = holders[claim["participant_id"]]
            if _lapsed_allowance(holder, claim, now, windows):
                continue
            details = {"claim_ids": [claim["claim_id"]], "owner": claim["participant_id"]}
            if claim["resource"]["resource_type"] != EXTERNAL_QUOTA:
                raise CooperationError(
                    "claim_conflict",
                    f"Resource held by {claim['participant_id']} (including quarantined claims); "
                    "wait for release or coordinate with the owner via cooperation_send/propose.",
                    **details,
                )
            details["resource_key"] = claim["resource"]["resource_key"]
            published = _published_next_free(holder, claim["resource"]["resource_key"])
            if published is not None:
                details["next_free_at"] = published
                wait_hint = f"wait until next_free_at ({published}) or release"
            else:
                wait_hint = "wait for its published next_free_at or release"
            raise CooperationError(
                "claim_conflict",
                f"External allowance held by {claim['participant_id']}; {wait_hint} before retrying.",
                **details,
            )

    def _declare_intent(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        resources = self._normalize(action["resources"], CooperationIdentity(**subject["identity"]))
        self._scope(resources, subject)
        if subject["running"]:
            raise CooperationError("claim_conflict", "Release current work unit before changing intent")
        dependency_ids = set()
        for dependency in action["dependencies"]:
            if (dependency["consumer_task"], dependency["consumer_attempt_id"]) != (subject["task_id"], subject["attempt_id"]):
                raise CooperationError("scope_denied", "Only the consumer can declare its dependency")
            dependency_id = digest([repo, None, dependency])
            if dependency_id in dependency_ids:
                raise CooperationError("invalid_request", "Duplicate dependency")
            dependency_ids.add(dependency_id)
        # Replace only this consumer's gates, preserving other tasks and accumulated wait.
        for row in db.execute("SELECT id,body FROM dependencies WHERE repository_id=? AND agreement_id IS NULL", (repo,)).fetchall():
            dep = json.loads(row[1])
            if (dep["consumer_task"], dep["consumer_attempt_id"]) == (subject["task_id"], subject["attempt_id"]):
                db.execute("DELETE FROM dependencies WHERE id=?", (row[0],))
        for dep in action["dependencies"]:
            self._attempt(db, repo, dep["producer_task"], dep["producer_attempt_id"])
            db.execute("INSERT INTO dependencies VALUES (?,?,?,?)", (digest([repo, None, dep]), repo, None, canonical(dep)))
        edges = self._dependencies(db, repo)
        cycle = find_cycle(self._declared_edges(db, repo))
        if cycle:
            raise CooperationError("dependency_cycle", cycle=cycle)
        was_waiting = subject["ready_since"]
        if was_waiting is not None:
            subject["eligible_wait_seconds"] += max(0, now - was_waiting)
        subject["ready_since"] = None if not resources or _task(subject) in {b for _, b in edges} else now
        if was_waiting is None and subject["ready_since"] is not None:
            subject["ready_sequence"] = revision
        priority = action["priority"]
        verified = self.priority_verifier(subject, priority)
        rank = {"background": 0, "normal": 1, "urgent": 2}[priority["value"]] if verified else 1
        if priority["source"] == "parent" and subject["participant_id"] != actor["participant_id"]:
            rank = actor["base_priority"]
        subject.update(intent=resources, base_priority=rank, priority_source=priority,
                       checkpoint_spec=action["checkpoint"])
        self._save_participant(db, subject)
        ready = self._queue(db, repo, now)
        return {"base_priority": rank, "priority_verified": bool(verified), "ready": ready[:100],
                "ready_count": len(ready), "ready_truncated": len(ready) > 100}

    def _check_bindings(self, db, subject, action, bindings, stage):
        """Check each task binding against the participant it names.

        A binding pins a task attempt: task, attempt, contract and parent never
        change for a participant, so a difference is ``scope_denied``. Its
        generation is the proposer's reading until that participant consents,
        and from then on the generation that consented, because consent belongs
        to the execution that gave it.

        - ``propose``: every reading is current. A proposer that its own call
          revives is checked on the generation that lapsed and then bound at
          the one the revival leaves (``_propose``).
        - ``acknowledge``: anyone may have recovered since the proposal or
          since consenting. A session that acts only at its turn boundaries
          recovers at the start of a turn unless its own next action revives
          it (``_revive_idle``), which also advances its generation; the subject consents from its
          current generation, and renewing consent never waits on another
          party's recovery, or two recovered consenters would block each other.
        - ``commit``: every party is on the generation that consented, since a
          recovery leaves earlier consent behind. Among acknowledgements only
          the final one reaches it: a renewal by a party that has already
          consented never completes the set. A checkpoint that names an
          agreement checks at this stage the binding of the participant it
          is recorded for, the child for a relayed call (``_checkpoint``),
          because the parties' checkpoints complete it.
        - ``execute``: the same, and every party is live.

        Only execution needs the other participants live. Consent is each
        participant's own act, so a peer's quiet spell does not void it, and
        two sessions that are never live at the same moment can still agree.
        """
        repo = subject["repository_id"]
        for identifier, binding in bindings.items():
            participant = self._participant(db, repo, identifier)
            if stage == "execute" or participant["status"] == "cancelled":
                self._live(participant)
            for key in ("task_id", "attempt_id", "contract_revision", "parent_id"):
                if binding.get(key) != participant.get(key):
                    raise CooperationError("scope_denied", "Proposal task binding changed")
            current = participant["generation"]
            if stage == "acknowledge":
                stale = binding["generation"] > current
            else:
                stale = binding["generation"] != current
            if stale:
                raise CooperationError("stale_generation", "A recovery left this participant's binding or consent behind",
                                       participant_id=identifier, generation=current)

    def _validate_terms(self, db, subject, action, *, stage):
        repo = subject["repository_id"]
        required = action["required_participants"]
        if subject["participant_id"] not in required or len(set(required)) != len(required):
            raise CooperationError("scope_denied", "Proposer must be a required participant; identities must be unique")
        bindings = {binding["participant_id"]: binding for binding in action["task_bindings"]}
        if set(bindings) != set(required) or len(bindings) != len(action["task_bindings"]):
            raise CooperationError("scope_denied", "Bind every required task exactly once")
        self._check_bindings(db, subject, action, bindings, stage)
        terms = dict(action["terms"])
        if terms["integrator"] not in required:
            raise CooperationError("scope_denied", "Integrator must be a required participant")
        normalized = []
        for resource in terms["resources"]:
            owner = resource["owner"]
            if owner not in required:
                raise CooperationError("scope_denied")
            participant = self._participant(db, repo, owner)
            resource = dict(resource)
            resource.pop("owner")
            resource = self._normalize([resource], CooperationIdentity(**participant["identity"]))[0]
            self._scope([resource], participant)
            for prior in normalized:
                if prior["owner"] != owner and resources_conflict(prior, resource):
                    raise CooperationError("claim_conflict", "Proposal assigns incompatible writers")
            normalized.append({**resource, "owner": owner})
        terms["resources"] = normalized
        edges = self._declared_edges(db, repo, exclude_agreement=action["agreement_id"])
        for dep in terms["dependencies"]:
            producer = self._attempt(db, repo, dep["producer_task"], dep["producer_attempt_id"])
            consumer = self._attempt(db, repo, dep["consumer_task"], dep["consumer_attempt_id"])
            if producer["participant_id"] not in required or consumer["participant_id"] not in required:
                raise CooperationError("scope_denied")
            edges.append((_task(producer), _task(consumer)))
        cycle = find_cycle(edges)
        if cycle:
            raise CooperationError("dependency_cycle", cycle=cycle)
        for contract in terms["artifact_contracts"]:
            if contract["producer"] not in required or contract["consumer"] not in required:
                raise CooperationError("scope_denied")
        return terms

    def _propose(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        terms = self._validate_terms(db, subject, action, stage="propose")
        previous = db.execute("SELECT body FROM agreements WHERE repository_id=? AND id=?", (repo, action["agreement_id"])).fetchone()
        counters = []
        if previous:
            old = json.loads(previous[0])
            if old["state"] not in ("proposed", "suspended") or action["supersedes"] != old["proposal_revision"] or action["proposal_revision"] != old["proposal_revision"] + 1:
                raise CooperationError("stale_revision", "Counterproposal needs the current proposed revision")
            counters = old["counterproposers"] if old["state"] == "proposed" else []
            if subject["participant_id"] in counters or set(action["required_participants"]) != set(old["required_participants"]):
                raise CooperationError("scope_denied", "Negotiation round cap reached or participant set changed")
            counters = counters + [subject["participant_id"]]
        elif action["proposal_revision"] != 1 or action["supersedes"] is not None:
            raise CooperationError("stale_revision")
        # A proposer this call revived was checked on the generation that
        # lapsed (``apply``); bind it at the one the call leaves, which the
        # response and the event carry. Otherwise the two are the same.
        bindings = [dict(binding, generation=subject["generation"])
                    if binding["participant_id"] == subject["participant_id"] else binding
                    for binding in action["task_bindings"]]
        agreement = {**action, "task_bindings": bindings, "terms": terms, "state": "proposed", "terms_digest": digest(terms),
                     "counterproposers": counters, "deadline": now + terms["acknowledgement_timeout_seconds"],
                     "revision": revision, "terminal_at": None}
        self._save_agreement(db, repo, agreement)
        db.execute("INSERT INTO proposals VALUES (?,?,?,?)", (repo, action["agreement_id"], action["proposal_revision"], canonical(agreement)))
        return {"agreement": agreement}

    def _acknowledge(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        agreement = self._agreement(db, repo, action["agreement_id"])
        if agreement["state"] == "expired" or now > agreement["deadline"]:
            raise CooperationError("proposal_expired")
        if agreement["state"] != "proposed" or agreement["proposal_revision"] != action["proposal_revision"] or agreement["terms_digest"] != action["terms_digest"]:
            raise CooperationError("stale_revision", "Acknowledge the exact current terms digest")
        relay = subject["participant_id"] != actor["participant_id"]
        if action["acceptance_mode"] != ("parent_relay" if relay else "self"):
            raise CooperationError("unauthorized_actor", "Do not misrepresent a parent relay as child acknowledgement")
        if subject["participant_id"] not in agreement["required_participants"]:
            raise CooperationError("scope_denied")
        acknowledgement = dict(action)
        if action["accepted_checkpoint"] is not None:
            # Consent cannot name an output that does not exist yet. Checkpoint
            # IDs are immutable in the journal, including across later units.
            checkpoints = []
            for identifier in agreement["required_participants"]:
                if identifier == subject["participant_id"]:
                    continue
                owner = self._participant(db, repo, identifier)
                checkpoint = owner.get("checkpoint")
                if checkpoint and checkpoint["checkpoint_id"] == action["accepted_checkpoint"] and checkpoint["release_ready"]:
                    checkpoints.append((identifier, checkpoint))
            if agreement["pattern"] != "handoff" or len(checkpoints) != 1:
                raise CooperationError("scope_denied", "Accept an existing unique release-ready checkpoint after inspection")
            acknowledgement.update(checkpoint_owner=checkpoints[0][0], checkpoint_digest=digest(checkpoints[0][1]))
        # Revalidate generations and original attempts on every acknowledgement,
        # then bind the generation that consents.
        self._validate_terms(db, subject, agreement, stage="acknowledge")
        for binding in agreement["task_bindings"]:
            if binding["participant_id"] == subject["participant_id"]:
                binding["generation"] = subject["generation"]
        db.execute("INSERT INTO acknowledgements VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET body=excluded.body", (repo, agreement["agreement_id"], agreement["proposal_revision"], subject["participant_id"], canonical(acknowledgement)))
        acknowledged = {row[0] for row in db.execute("SELECT participant_id FROM acknowledgements WHERE repository_id=? AND agreement_id=? AND proposal_revision=?", (repo, agreement["agreement_id"], agreement["proposal_revision"]))}
        if acknowledged == set(agreement["required_participants"]):
            self._check_bindings(db, subject, agreement,
                                 {binding["participant_id"]: binding for binding in agreement["task_bindings"]}, "commit")
            holders ={held["participant_id"]: held for held in bodies(db, "participants", repo)}
            windows = self._windows(db, repo)
            for resource in agreement["terms"]["resources"]:
                owner = self._participant(db, repo, resource["owner"])
                if agreement["pattern"] == "handoff":
                    # A committed handoff does not transfer anything yet. The old
                    # owner retains the claim until its release-ready transfer.
                    for claim in bodies(db, "claims", repo):
                        if claim["participant_id"] in agreement["required_participants"]:
                            continue
                        if not resources_conflict(resource, claim["resource"]):
                            continue
                        # The same exception as the acquire and agreement paths:
                        # a lapsed holder's allowance claim excludes nobody, or
                        # one crash would shut handoff coordination for it too.
                        if _lapsed_allowance(holders[claim["participant_id"]], claim, now, windows):
                            continue
                        raise CooperationError("claim_conflict")
                else:
                    self._claim_conflicts(db, repo, owner, [resource], now)
            for other in bodies(db, "agreements", repo):
                if other["agreement_id"] == agreement["agreement_id"] or other["state"] not in ASSIGNING_AGREEMENT_STATES:
                    continue
                for resource in agreement["terms"]["resources"]:
                    competing = [prior for prior in other["terms"]["resources"]
                                 if resource["owner"] != prior["owner"] and resources_conflict(resource, prior)
                                 and not _stale_assignment(holders.get(prior["owner"]), prior, other, now, windows)]
                    if competing:
                        raise CooperationError("claim_conflict", "Competing committed agreement")
            # A party that has gone quiet since consenting leaves the agreement
            # suspended at once, exactly as _suspect would on its next
            # reconciliation. Its consent stands until that party recovers.
            quiet = [holders[identifier] for identifier in agreement["required_participants"]
                     if not self._is_live(holders[identifier])]
            if quiet:
                agreement.update(state="suspended", reason=quiet[0].get("reason"))
            else:
                agreement["state"] = "committed"
            db.execute("DELETE FROM dependencies WHERE repository_id=? AND agreement_id=?", (repo, agreement["agreement_id"]))
            for dep in agreement["terms"]["dependencies"]:
                db.execute("INSERT OR IGNORE INTO dependencies VALUES (?,?,?,?)", (digest([repo, agreement["agreement_id"], dep]), repo, agreement["agreement_id"], canonical(dep)))
        agreement["revision"] = revision
        self._save_agreement(db, repo, agreement)
        return {"agreement": agreement, "acknowledged": sorted(acknowledged)}

    def _reject(self, db, subject, actor, action, now, revision):
        agreement = self._agreement(db, subject["repository_id"], action["agreement_id"])
        if subject["participant_id"] not in agreement["required_participants"]:
            raise CooperationError("unauthorized_actor")
        if agreement["state"] != "proposed" or agreement["proposal_revision"] != action["proposal_revision"]:
            raise CooperationError("stale_revision")
        agreement.update(state="rejected", reason=action["reason"], terminal_at=now, revision=revision)
        self._save_agreement(db, subject["repository_id"], agreement)
        return {"agreement": agreement}

    def _acquire(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        resources = self._normalize(action["resources"], CooperationIdentity(**subject["identity"]))
        self._scope(resources, subject)
        if subject["running"] or any(c["participant_id"] == subject["participant_id"] for c in bodies(db, "claims", repo)):
            raise CooperationError("claim_conflict", "Acquire the complete set once; release before waiting for another set")
        if _task(subject) in {consumer for _, consumer in self._dependencies(db, repo)}:
            raise CooperationError("dependency_wait", "Consumer must accept the exact artifact first")
        for queued in self._queue(db, repo, now):
            if queued["participant_id"] == subject["participant_id"]:
                break
            if any(resources_conflict(resource, waiting) for resource in resources for waiting in queued["resources"]):
                raise CooperationError("priority_wait", "An earlier ready work unit has resource priority", participant_id=queued["participant_id"])
        if any(resource["resource_type"] == "heavy_execution" for resource in resources):
            if self.heavy_admission is None or not self.heavy_admission(subject, resources):
                raise CooperationError("execution_lease_required", "Existing host heavy-execution lease admission is required")
        agreement = None
        if action["agreement_id"]:
            agreement = self._agreement(db, repo, action["agreement_id"])
            if agreement["state"] not in ("committed", "active", "checkpointed"):
                raise CooperationError("scope_denied", "Current committed agreement required")
            owned = [r for r in agreement["terms"]["resources"] if r["owner"] == subject["participant_id"]]
            if any(not self._within(resource, owned) for resource in resources):
                raise CooperationError("scope_denied")
            self._validate_terms(db, subject, agreement, stage="execute")
        holders = {held["participant_id"]: held for held in bodies(db, "participants", repo)}
        windows = self._windows(db, repo)
        for other in bodies(db, "agreements", repo):
            if other["state"] in ASSIGNING_AGREEMENT_STATES:
                for owned in other["terms"]["resources"]:
                    if owned["owner"] == subject["participant_id"]:
                        continue
                    if not any(resources_conflict(resource, owned) for resource in resources):
                        continue
                    # An allowance assigned to a session that went silent, or
                    # that has since recovered into a new generation, excludes
                    # nobody, exactly as its claim stops excluding in
                    # _claim_conflicts: otherwise one crash under an agreement
                    # would freeze that reviewer for every other session.
                    if _stale_assignment(holders.get(owned["owner"]), owned, other, now, windows):
                        continue
                    raise CooperationError(
                        "claim_conflict",
                        "Resource assigned by a committed agreement",
                        owner=owned["owner"],
                    )
        self._claim_conflicts(db, repo, subject, resources, now)
        due = now + action["checkpoint"]["max_interval_seconds"]
        claims = []
        for resource in resources:
            claim = {"claim_id": str(uuid.uuid4()), "repository_id": repo, "participant_id": subject["participant_id"],
                     "generation": subject["generation"], "agreement_id": action["agreement_id"], "revision": revision,
                     "resource": resource, "work_unit_id": action["work_unit_id"], "quarantined": False,
                     "acquired_at": now, "checkpoint_due": due}
            db.execute("INSERT INTO claims VALUES (?,?,?,?)", (claim["claim_id"], repo, subject["participant_id"], canonical(claim)))
            claims.append(claim)
        subject.update(running=True, ready_since=None, eligible_wait_seconds=0, checkpoint=None)
        self._set_window(db, subject, due)
        if actor["participant_id"] != subject["participant_id"]:
            # The relaying parent makes the unit's calls, so the unit's window
            # keeps it live too (#782). It counts from the parent's own call, and
            # a shorter one never cuts the time the parent already has from a
            # unit of its own, a coordinator start or a renewal.
            self._extend_window(db, actor, windows, due)
        if agreement:
            agreement.update(state="active", revision=revision)
            self._save_agreement(db, repo, agreement)
        return {"claims": claims, "execution_admitted": bool(any(r["resource_type"] == "heavy_execution" for r in resources))}

    def _heartbeat(self, db, subject, actor, action, now, revision):
        overdue = [c["claim_id"] for c in bodies(db, "claims", subject["repository_id"]) if c["participant_id"] == subject["participant_id"] and now > c["checkpoint_due"]]
        return {"checkpoint_required": overdue}

    def _checkpoint(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        if db.execute("SELECT 1 FROM checkpoints WHERE repository_id=? AND participant_id=? AND checkpoint_id=?", (repo, subject["participant_id"], action["checkpoint_id"])).fetchone():
            raise CooperationError("stale_revision", "Checkpoint identifiers are immutable; record a new checkpoint")
        db.execute("INSERT INTO checkpoints VALUES (?,?,?,?)", (repo, subject["participant_id"], action["checkpoint_id"], canonical(action)))
        for artifact in action["artifacts"]:
            if (artifact["producer_task_id"], artifact["producer_attempt_id"], artifact["repository_id"]) != (subject["task_id"], subject["attempt_id"], repo):
                raise CooperationError("scope_denied", "Artifact producer must match original task attempt")
            old = db.execute("SELECT participant_id,body FROM artifacts WHERE repository_id=? AND id=?", (repo, artifact["artifact_id"])).fetchone()
            if old and old[0] != subject["participant_id"]:
                raise CooperationError("unauthorized_actor")
            if old and canonical(artifact) != old[1]:
                db.execute("DELETE FROM acceptances WHERE repository_id=? AND artifact_id=?", (repo, artifact["artifact_id"]))
                for dependency in bodies(db, "dependencies", repo):
                    if dependency["artifact_id"] == artifact["artifact_id"]:
                        consumer = self._attempt(db, repo, dependency["consumer_task"], dependency["consumer_attempt_id"])
                        if consumer["running"]:
                            self._suspect(db, consumer, "accepted_artifact_changed")
            db.execute("INSERT INTO artifacts VALUES (?,?,?,?) ON CONFLICT(repository_id,id) DO UPDATE SET body=excluded.body", (artifact["artifact_id"], repo, subject["participant_id"], canonical(artifact)))
        subject["checkpoint"] = {**action, "revision": revision, "created_at": now}
        if action["external_quota"]:
            self._scope([{"resource_type": EXTERNAL_QUOTA, "resource_key": observation["resource_key"],
                          "access": EXTERNAL_QUOTA_ACCESS} for observation in action["external_quota"]], subject)
            if any(observation["observed_at"] > now + OBSERVATION_SKEW_SECONDS
                   for observation in action["external_quota"]):
                raise CooperationError("invalid_request",
                                       "An allowance observation cannot be dated past this coordinator's clock")
            # One observation of each kind per allowance, decided by the time
            # of the evidence rather than of the publication: a session may
            # report an older response after a newer one. A pause and a record
            # of allowance already spent say different things, so both are kept.
            published: dict[tuple[str, str], dict] = {}
            for observation in (*subject.get("external_quota", ()), *action["external_quota"]):
                identity = (observation["resource_key"], observation["kind"])
                prior = published.get(identity)
                if prior is None or observation["observed_at"] >= prior["observed_at"]:
                    published[identity] = observation
            # A pause still in the future is what other sessions wait on, so
            # the bound drops expired pauses and spent-allowance records first
            # and never a live pause: losing one would let the next holder
            # request a review inside it.
            def order(item):
                return item[1]["observed_at"], item[0]

            live_keys = {identity for identity, observation in published.items()
                         if observation["kind"] == "paused" and observation["next_free_at"] > now}
            if len(live_keys) > MAX_ITEMS:
                # Unreachable while a participant's scope is bounded by this
                # same MAX_ITEMS, because publishing is scope bound: at most
                # one live pause per registered allowance. Pauses cannot
                # accumulate past it either, since scope is written once, when
                # register creates the participant, and a wider assignment
                # needs a new attempt. It stays as a loud failure in case the
                # two bounds ever diverge, because the alternative is dropping
                # a pause that other sessions are waiting on.
                raise CooperationError("invalid_request",
                                       "More live allowance pauses than one participant can publish")
            live = sorted((item for item in published.items() if item[0] in live_keys), key=order)
            rest = sorted((item for item in published.items() if item[0] not in live_keys), key=order)
            kept = live + rest[max(0, len(live) + len(rest) - MAX_ITEMS):]
            subject["external_quota"] = [observation for _, observation in sorted(kept, key=order)]
        if action["agreement_id"]:
            agreement = self._agreement(db, repo, action["agreement_id"])
            if subject["participant_id"] not in agreement["required_participants"]:
                raise CooperationError("unauthorized_actor")
            if agreement["state"] not in ("active", "checkpointed", "committed"):
                raise CooperationError("scope_denied")
            # A checkpoint toward an agreement counts toward its completion, so
            # it needs the consent of the participant it is recorded for (the
            # child, for a relayed call), as acquire and handoff do: a recovery leaves earlier consent behind, and a
            # committed agreement refuses a revision, so the new generation
            # works under a fresh agreement instead of completing this one.
            binding = next((b for b in agreement["task_bindings"] if b["participant_id"] == subject["participant_id"]), None)
            if binding is None:
                raise CooperationError("scope_denied", "Bind every required task exactly once")
            self._check_bindings(db, subject, agreement, {subject["participant_id"]: binding}, "commit")
            agreement.update(state="checkpointed", revision=revision)
            self._save_agreement(db, repo, agreement)
        return {"checkpoint_id": action["checkpoint_id"]}

    def _claim_set(self, db, subject, references, *, all_owned=False):
        owned = {c["claim_id"]: c for c in bodies(db, "claims", subject["repository_id"]) if c["participant_id"] == subject["participant_id"]}
        identifiers = [ref["claim_id"] for ref in references]
        if len(set(identifiers)) != len(identifiers) or (all_owned and set(identifiers) != set(owned)):
            raise CooperationError("stale_revision", "Reconcile the complete exact held claim set")
        for ref in references:
            if ref["claim_id"] not in owned or owned[ref["claim_id"]]["revision"] != ref["expected_revision"]:
                raise CooperationError("stale_revision", "Claim ownership/revision changed")
        return [owned[identifier] for identifier in identifiers]

    def _complete_agreements(self, db, repo, now, revision):
        claims = bodies(db, "claims", repo)
        for agreement in bodies(db, "agreements", repo):
            if agreement["state"] != "checkpointed" or any(c["agreement_id"] == agreement["agreement_id"] for c in claims):
                continue
            contracts = agreement["terms"]["artifact_contracts"]
            parties = [self._participant(db, repo, identifier) for identifier in agreement["required_participants"]]
            # Every checkpoint counted here must come from the generation that
            # consented. ``_checkpoint`` refuses any other, and a recovery
            # clears the checkpoint it leaves behind, so a journal this
            # coordinator wrote passes. A checkpoint that a coordinator from
            # before that refusal recorded for a recovered party is carried
            # across an upgrade unchecked, and a start no longer suspends its
            # agreement (#901), so the consent is checked again where it is
            # consumed.
            bound = {binding["participant_id"]: binding["generation"] for binding in agreement["task_bindings"]}
            if any(bound.get(party["participant_id"]) != party["generation"] for party in parties):
                continue
            checkpoints = [party.get("checkpoint") for party in parties]
            # A checkpoint names its agreement and not the revision it was
            # recorded under. None is accepted while a revision is proposed,
            # so one from after the current revision was proposed belongs to
            # it, and an earlier one says nothing about its terms.
            proposal = db.execute("SELECT body FROM proposals WHERE repository_id=? AND agreement_id=? AND revision=?",
                                  (repo, agreement["agreement_id"], agreement["proposal_revision"])).fetchone()
            proposed_at = json.loads(proposal[0])["revision"]
            completed_checks = all(cp and cp["agreement_id"] == agreement["agreement_id"] and cp["revision"] > proposed_at and cp["release_ready"] and cp["checks"] and all(check["status"] == "passed" for check in cp["checks"]) for cp in checkpoints)
            accepted_contracts = True
            for contract in contracts:
                artifact = db.execute("SELECT participant_id FROM artifacts WHERE repository_id=? AND id=?", (repo, contract["artifact_id"])).fetchone()
                if not artifact or artifact[0] != contract["producer"] or not self._accepted(db, repo, contract["artifact_id"], contract["consumer"]):
                    accepted_contracts = False
            if completed_checks and accepted_contracts:
                agreement.update(state="completed", terminal_at=now, revision=revision)
                self._save_agreement(db, repo, agreement)

    def _release(self, db, subject, actor, action, now, revision):
        claims = self._claim_set(db, subject, action["claims"])
        if not subject.get("checkpoint") or not subject["checkpoint"]["release_ready"]:
            raise CooperationError("scope_denied", "Record a release-ready checkpoint before relinquishing execution")
        for claim in claims:
            db.execute("DELETE FROM claims WHERE id=?", (claim["claim_id"],))
        remaining = any(c["participant_id"] == subject["participant_id"] for c in bodies(db, "claims", subject["repository_id"]))
        subject.update(running=remaining, ready_since=None, eligible_wait_seconds=0, intent=[])
        self._complete_agreements(db, subject["repository_id"], now, revision)
        return {"released": [c["claim_id"] for c in claims]}

    def _handoff(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        if subject["participant_id"] != action["old_owner"] or subject["generation"] != action["old_generation"]:
            raise CooperationError("unauthorized_actor")
        new = self._participant(db, repo, action["new_owner"])
        self._live(new)
        if new["service_epoch"] != self.epoch or now >= _renewable_until(new):
            # Inside its reconnection window a participant is live on the
            # strength of what happened before the coordinator stopped, or of
            # mailbox retries answered from their receipts (#901).
            # That keeps what it holds; it is not enough to be handed a claim,
            # since a session that ended while the coordinator was away would
            # take the claim into quarantine with it, out of the old owner's
            # reach. The same holds for one that a renewal confirmed in the
            # window and whose bound has run out since: only the window still
            # keeps it live, and no renewal can carry it past that.
            leased = db.execute("SELECT 1 FROM participant_leases WHERE participant_id=? AND generation=?",
                                (new["participant_id"], new["generation"])).fetchone()
            renewal = RENEWAL_CONFIRMS if leased and self._vouched(db, new, now) else NO_RENEWAL_CONFIRMS
            raise CooperationError("stale_generation", NEW_OWNER_UNCONFIRMED.format(renewal=renewal),
                                   generation=new["generation"], service_epoch=self.epoch,
                                   participant_id=new["participant_id"])
        if new["running"] or any(c["participant_id"] == new["participant_id"] for c in bodies(db, "claims", repo)):
            raise CooperationError("claim_conflict", "New owner already holds a work unit")
        if _task(new) in {consumer for _, consumer in self._dependencies(db, repo)}:
            raise CooperationError("dependency_wait")
        if new["generation"] != action["new_generation"]:
            raise CooperationError("stale_generation")
        checkpoint = subject.get("checkpoint")
        if not checkpoint or not checkpoint["release_ready"] or checkpoint["checkpoint_id"] != action["checkpoint_id"]:
            raise CooperationError("scope_denied", "Old owner must first record the exact release-ready checkpoint")
        agreement = self._agreement(db, repo, action["agreement_id"])
        if agreement["pattern"] != "handoff" or agreement["state"] not in ("committed", "active", "checkpointed"):
            raise CooperationError("scope_denied")
        # Recovery advances generations without rewriting old consent. Apply
        # the same current task-binding checks used by acquire.
        self._validate_terms(db, subject, agreement, stage="execute")
        acknowledgement = db.execute("SELECT body FROM acknowledgements WHERE repository_id=? AND agreement_id=? AND proposal_revision=? AND participant_id=?", (repo, agreement["agreement_id"], agreement["proposal_revision"], new["participant_id"])).fetchone()
        accepted = json.loads(acknowledgement[0]) if acknowledgement else {}
        if (accepted.get("accepted_checkpoint") != action["checkpoint_id"] or
                accepted.get("checkpoint_owner") != subject["participant_id"] or accepted.get("checkpoint_digest") != digest(checkpoint)):
            raise CooperationError("scope_denied", "New owner must accept the exact checkpoint")
        claims = self._claim_set(db, subject, action["claims"], all_owned=True)
        self._scope([c["resource"] for c in claims], new)
        owned = [r for r in agreement["terms"]["resources"] if r["owner"] == new["participant_id"]]
        if any(not self._within(c["resource"], owned) for c in claims):
            raise CooperationError("scope_denied")
        # The new owner makes no call here, so its window counts from its own
        # last call, not from the handoff: a new owner that went silent after
        # acknowledging is suspected, and its allowance freed, as soon as it
        # would be after an acquire of its own.
        due = min(now, new["last_seen"]) + agreement["terms"]["checkpoint"]["max_interval_seconds"]
        for claim in claims:
            claim.update(participant_id=new["participant_id"], generation=new["generation"], revision=revision,
                         agreement_id=agreement["agreement_id"], acquired_at=now, checkpoint_due=due)
            db.execute("UPDATE claims SET participant_id=?,body=? WHERE id=?", (new["participant_id"], canonical(claim), claim["claim_id"]))
        subject.update(running=False, ready_since=None, intent=[])
        new.update(running=True, ready_since=None, eligible_wait_seconds=0, checkpoint=None)
        # A shorter handed interval must not cut a window the new owner already
        # has: that window may be what keeps it live at this very moment.
        # Whatever gave it, a unit, a coordinator start or a renewal, has a
        # bound of its own, and the longer one stays inside it.
        self._extend_window(db, new, self._windows(db, repo), due)
        self._save_participant(db, new)
        agreement.update(state="active", revision=revision)
        self._save_agreement(db, repo, agreement)
        return {"claims": claims}

    def _accept_artifact(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        row = db.execute("SELECT body FROM artifacts WHERE repository_id=? AND id=?", (repo, action["artifact_id"])).fetchone()
        if not row:
            raise CooperationError("scope_denied", "Artifact not recorded")
        artifact = json.loads(row[0])
        for key in ("digest", "head_revision", "producer_task_id", "producer_attempt_id"):
            if artifact[key] != action[key]:
                raise CooperationError("artifact_mismatch", "Artifact changed; inspect the current revision and digest")
        if (action["consumer_task_id"], action["consumer_attempt_id"]) != (subject["task_id"], subject["attempt_id"]):
            raise CooperationError("scope_denied")
        if action["decision"] == "accepted" and (not action["checks"] or any(check["status"] != "passed" for check in action["checks"])):
            raise CooperationError("scope_denied", "Acceptance requires recorded passing consumer checks")
        db.execute("INSERT INTO acceptances VALUES (?,?,?,?) ON CONFLICT DO UPDATE SET body=excluded.body", (repo, action["artifact_id"], subject["participant_id"], canonical(action)))
        # The common transition updates wait clocks only when readiness changes;
        # accepting unrelated evidence must not reset accumulated eligible wait.
        self._complete_agreements(db, repo, now, revision)
        return {"accepted": action["decision"] == "accepted"}

    def _cancel(self, db, subject, actor, action, now, revision):
        repo = subject["repository_id"]
        if action["agreement_id"]:
            agreement = self._agreement(db, repo, action["agreement_id"])
            if subject["participant_id"] not in agreement["required_participants"]:
                raise CooperationError("unauthorized_actor")
            if agreement["state"] in TERMINAL_AGREEMENT_STATES:
                raise CooperationError("stale_revision", "Terminal agreements cannot be cancelled again")
            agreement.update(state="cancelled", reason=action["reason"], terminal_at=now, revision=revision)
            self._save_agreement(db, repo, agreement)
            # Cancellation never releases another execution's claims.
            return {"agreement": agreement}
        held = [c for c in bodies(db, "claims", repo) if c["participant_id"] == subject["participant_id"]]
        if held:
            self._suspect(db, subject, "cancel_requested")
            return {"cancel_pending": True, "guidance": "Stop execution, inspect its checkpoint, recover and release exact claims"}
        subject.update(status="cancelled", running=False, intent=[], terminal_at=now)
        return {"cancelled": True}

    def _recover(self, db, subject, actor, action, now, revision):
        if action["service_epoch"] != self.epoch or action["previous_generation"] != subject["generation"]:
            raise CooperationError("stale_generation", generation=subject["generation"], service_epoch=self.epoch)
        reconciliation = action["reconciliation"]
        evidence = action["execution_evidence"]
        if not reconciliation["inspected"] or not evidence["reference"] or not evidence["execution_id"]:
            raise CooperationError("scope_denied", "Execution-stop evidence and inspected checkpoint are required")
        claims = self._claim_set(db, subject, action["claims"], all_owned=True)
        checkpoint = subject.get("checkpoint")
        if checkpoint and checkpoint["checkpoint_id"] != reconciliation["checkpoint_id"]:
            raise CooperationError("stale_revision", "Inspect the latest recorded checkpoint")
        if evidence["kind"] == "released" and (not checkpoint or not checkpoint["release_ready"]):
            message = "Release evidence needs a release-ready checkpoint"
            # An earlier recovery clears the checkpoint, so a second one cannot
            # cite the release again; name the kind that is left (#620), but
            # only where a stopped attestation releases nothing: the subject's
            # own call with no checkpoint and no claim, never a relay or a holder.
            if not checkpoint and not claims and subject["participant_id"] == actor["participant_id"]:
                message += ("; this participant has no checkpoint and holds no claim, so once its execution "
                            "has stopped and its state is inspected, report execution_evidence kind stopped")
            raise CooperationError("scope_denied", message)
        if subject["status"] == "active" and subject["service_epoch"] != self.epoch:
            # No call and no renewal has confirmed this participant since the
            # coordinator started (#901). A start used to suspect it before any
            # recovery, so the recovery leaves its agreements as that suspicion
            # did: suspended, to be revised with fresh bindings, never completed
            # by the new generation on the consent the stopped execution gave.
            self._suspect(db, subject, "coordinator_restart")
        # Reconciliation releases enumerated claims. Fresh generation must acquire anew.
        for claim in claims:
            db.execute("DELETE FROM claims WHERE id=?", (claim["claim_id"],))
        subject.update(generation=subject["generation"] + 1, service_epoch=self.epoch, status="active",
                       reason=None, running=False, ready_since=None, eligible_wait_seconds=0, intent=[], checkpoint=None)
        self._set_window(db, subject, None)
        return {"released": [c["claim_id"] for c in claims], "reconciled": True,
                "guidance": "Recovery leaves earlier consent behind: acknowledge a still-proposed agreement again; a committed one needs a fresh agreement before conflicting work"}

    @staticmethod
    def _vouched(db, participant, now):
        """Whether a session process's renewal may keep this silent participant live at ``now`` (#900).

        A process proves that its client runs, not that the model behind a
        participant still works: a conversation that ended or lost its context
        leaves its participant behind in a process that goes on renewing. So a
        process vouches only where a wrong guess costs nobody else. That is a
        participant inside a work unit that holds no external allowance, since
        its claims exclude other sessions while quarantined anyway, and one
        that holds nothing and waits for nothing. It never vouches for an
        external allowance, held or assigned by an agreement: an allowance
        excludes every other session only while its holder is live, so an
        abandoned one has to lapse as it did before. Only an agreement in a
        state that assigns counts (``ASSIGNING_AGREEMENT_STATES``). A proposal
        excludes nobody, so if it counted, one call of any peer that names a
        file holder as an allowance's owner would end that holder's renewals.
        Nor does an assignment count that binds an earlier generation of the
        participant, since it excludes nobody any more (``_stale_assignment``).
        Nor does a process vouch for a declared next unit, whose place in the
        ready queue refuses the acquires behind it.

        And it vouches for nobody whose own last call is ``LEASE_TTL_SECONDS``
        old (``_renewable_until``). The window of a coordinator start can keep
        such a participant live a little longer. A renewal in that time gives
        it nothing and says nothing about its model, so it does not confirm it
        either: a handoff would otherwise move a claim to an owner that lapses
        when the window closes.
        """
        if now >= _renewable_until(participant):
            return False
        repo, identifier = participant["repository_id"], participant["participant_id"]
        held = [claim["resource"]["resource_type"] for claim in bodies(db, "claims", repo)
                if claim["participant_id"] == identifier]
        if EXTERNAL_QUOTA in held or (not held and participant.get("intent")):
            return False
        return not any(agreement["state"] in ASSIGNING_AGREEMENT_STATES
                       and any(owned["owner"] == identifier and owned["resource_type"] == EXTERNAL_QUOTA
                               for owned in agreement["terms"]["resources"])
                       and not _left_by_recovery(participant, agreement)
                       for agreement in bodies(db, "agreements", repo))

    def renew_lease(self, lease):
        """Extend the liveness of the participants that the session process sending ``lease`` holds (#900).

        A session process, the bridge between a client and this daemon, calls
        this on a timer while its client is alive, so a participant stays live
        while its model can make no call: inside one long tool call, or waiting
        for an approval. It is no model's act: it moves no revision, writes no
        event, changes no status and leaves ``last_seen`` alone, which is what
        ``LEASE_TTL_SECONDS`` is counted from. Only a participant that is still
        live, on the generation its grant names, and that a process may vouch
        for (``_vouched``), is extended. One that has lapsed, is suspected or is
        cancelled comes back as before, by its own next action or ``recover``.
        A reconciliation writes events, so a renewal does not reconcile first, as
        every caller of ``_is_live`` must: it asks what ``_reconcile`` asks,
        whether the participant is active and its deadline has not passed.

        A coordinator start ends no lease (#901): the participant keeps its
        generation, and the first renewal inside its reconnection window also
        confirms it in the new epoch (``_confirm``), so that its silence once
        renewals stop is an ordinary lapse and not a missed reconnection. A
        participant this process may not vouch for is not confirmed either, one
        past the bound included: it has the window for a call of its own.

        A process whose grants leave no live participant is refused, so a key
        that is not a holder's renews nothing and the process can stop. One
        that holds live participants none of which it may vouch for at the
        moment is answered with ``renewed`` 0 instead: that is a decision about
        now, such as an agreement that assigns one of them an allowance, which
        another party can cancel while the participant is still live, so the
        process keeps asking until a refusal says nothing it holds is live any
        more. ``live_for`` says for how many more seconds the longest-lived of
        them stays live with no further renewal reaching this coordinator. That
        is no time to stop asking after: this coordinator may be away then, and
        its next start gives them a window of its own. So a process whose
        renewals go unanswered goes on for ``LEASE_TTL_SECONDS`` after the last
        answer (``LEASE_UNANSWERED_FOR`` in the bridges), past which it may
        vouch for none of them that has not called since. ``renew_after``
        shrinks to half the time left of the soonest to lapse of the
        participants it did not extend, once that is under two intervals
        (``LEASE_RENEW_MIN_SECONDS``), and ``renew_for`` names how long that
        wait holds: that participant's time left, or ``live_for`` when every
        live participant was extended.
        """
        try:
            self._available()
            holder = lease_holder(lease)
            if holder is None:
                raise CooperationError("invalid_request", "A lease key is required")
            with self.store.transaction() as db:
                self._epoch_check(db)
                # Read once the journal is held: a deadline that passes while this renewal waits
                # for the lock has passed, and the answer's times count from when it was decided.
                now = self.clock()
                # Distinct, since a child that calls through its parent's process has that holder in both its rows.
                rows = db.execute("SELECT l.generation, p.body FROM (SELECT DISTINCT participant_id, generation "
                                  "FROM participant_leases WHERE holder=?) l "
                                  "JOIN participants p ON p.id = l.participant_id", (holder,)).fetchall()
                windows, live, held_out, renewed = {}, [], [], 0
                for generation, body in rows:
                    participant = json.loads(body)
                    repo = participant["repository_id"]
                    if repo not in windows:
                        windows[repo] = self._windows(db, repo)
                    if (participant["generation"] != generation or participant["status"] != "active"
                            or _lapsed_holder(participant, now, windows[repo])):
                        continue
                    live.append(participant)
                    if self._vouched(db, participant, now):
                        self._extend_window(db, participant, windows[repo], min(
                            now + HEARTBEAT_DEADLINE_SECONDS, _renewable_until(participant)))
                        if participant["service_epoch"] != self.epoch:
                            self._confirm(participant)
                            self._save_participant(db, participant)
                        renewed += 1
                    else:
                        held_out.append(participant)
                if not live:
                    raise CooperationError("unauthorized_actor", "This session process holds no live participant to renew")
                left = {participant["participant_id"]: _live_until(participant, windows[participant["repository_id"]]) - now
                        for participant in live}
                live_for = max(left.values())
                # A participant the answer extended gains nothing from an earlier renewal; one it held
                # out may become one to extend before its time is over, so ask again before then.
                soonest = min((left[participant["participant_id"]] for participant in held_out), default=None)
                renew_after = (LEASE_RENEW_SECONDS if soonest is None
                               else min(LEASE_RENEW_SECONDS, max(soonest / 2, LEASE_RENEW_MIN_SECONDS)))
                # How long that wait holds: past the time it was named for, it has no reason to be short.
                renew_for = live_for if soonest is None else soonest
                return {"protocol": PROTOCOL, "status": "ok", "renewed": renewed, "renew_after": round(renew_after, 3),
                        "renew_for": round(renew_for, 3), "live_for": round(live_for, 3)}
        except CooperationError as error:
            return _error(error)

    def collect_terminal(self):
        """Owner-configured retention; active receipts/events never expire.

        Participant tombstones and proposal history stay durable. Only a contiguous
        terminal event prefix is collected, so a cursor never skips active events.
        """
        self._available()
        cutoff = self.clock() - self.retention_seconds
        with self.store.transaction() as db:
            self._epoch_check(db)
            removed = 0
            for repo in [r[0] for r in db.execute("SELECT id FROM repositories")]:
                participants = bodies(db, "participants", repo)
                held = {claim["participant_id"] for claim in bodies(db, "claims", repo)}
                parents = {participant.get("parent_id") for participant in participants}
                active_parties = {party for agreement in bodies(db, "agreements", repo)
                                  if agreement["state"] not in ("completed", "cancelled", "expired", "rejected")
                                  for party in agreement["required_participants"]}
                retired = False
                for participant in participants:
                    participant_id = participant["participant_id"]
                    used = db.execute("SELECT 1 FROM participant_activity WHERE participant_id=?", (participant_id,)).fetchone()
                    if (participant["status"] == "cancelled" or participant["created_at"] >= cutoff
                            or used or participant_id in held | parents | active_parties):
                        continue
                    # No successful authenticated use ever occurred. This is the
                    # lost-registration-response case, never established ownership.
                    participant.update(status="cancelled", terminal_at=self.clock(),
                                       reason="unused_registration_retired", generation=participant["generation"] + 1)
                    self._save_participant(db, participant)
                    db.execute("UPDATE participants SET verifier='' WHERE id=?", (participant_id,))
                    retired = True
                if retired:
                    db.execute("UPDATE repositories SET revision=revision+1 WHERE id=?", (repo,))
                terminal = {a["agreement_id"] for a in bodies(db, "agreements", repo) if a.get("terminal_at") is not None and a["terminal_at"] < cutoff}
                cancelled = {p["participant_id"] for p in bodies(db, "participants", repo) if p["status"] == "cancelled" and p.get("terminal_at", self.clock()) < cutoff}
                minimum = 0
                for event in db.execute("SELECT cursor,agreement_id,body,created_at FROM events WHERE repository_id=? ORDER BY cursor", (repo,)).fetchall():
                    envelope = json.loads(event[2])
                    actor = envelope["subject_id"] if envelope["kind"] == "reconcile" else envelope["actor_id"]
                    if event[3] >= cutoff or not (event[1] in terminal or (event[1] is None and actor in cancelled)):
                        break
                    db.execute("DELETE FROM events WHERE cursor=?", (event[0],))
                    minimum = event[0]
                    removed += 1
                if minimum:
                    db.execute("UPDATE repositories SET minimum_cursor=MAX(minimum_cursor,?) WHERE id=?", (minimum, repo))
                for row in db.execute("SELECT participant_id,operation_id,agreement_id,created_at FROM receipts WHERE repository_id=?", (repo,)).fetchall():
                    if row[3] < cutoff and (row[2] in terminal or (row[2] is None and row[0] in cancelled)):
                        db.execute("DELETE FROM receipts WHERE repository_id=? AND participant_id=? AND operation_id=?", (repo, row[0], row[1]))
            return removed

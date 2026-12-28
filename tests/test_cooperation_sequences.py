"""Random sequences of cooperation actions on the real service, checked on the way and at the end (#1149).

The example tests replay sequences somebody thought of; many defects of this
service came from orders nobody did. Here three participants work at random on
one coordinator with a fake clock, and ``World`` compares what the service
shows with what its accepted answers entitle each participant to. The rules come
from docs/agent-cooperation/protocol.md and runtime.md:

- ``exclusion``: two live participants never both hold one resource, and what
  is not an external allowance keeps its one holder even while that is silent;
- ``ownership``: claims change only by an accepted call of their participant, or
  by a handoff to it, and only a recovery or a revival starts a generation;
- ``silence``: a participant is suspected when the time its last answers allow
  is over, never before, and only an accepted call of its own renews that time;
- ``consent``: no action is accepted on a generation or a consent that a
  recovery replaced;
- ``refusal``: a call is refused for a reason of the protocol, never because the
  service failed inside;
- ``resend``: the same call sent again gets the same answer and changes nothing;
- ``way out``: no block is permanent. At the end of every sequence the allowance
  is free for the others while its holder never comes back, and for everybody
  after the recoveries alone; the branch, once open agreements are cancelled.

Not checked: that a call with an old revision is refused, that an agreement
keeps others off what it assigns and completes only with everybody's
checkpoint, that a suspicion suspends it, and that nothing is handed to an owner
that has not called since a coordinator start. The example tests are for those.

Undone fixes found, out of four: 4. ``test_an_undone_fix_is_found_again``
undoes each past fix that #1149 names and expects the sequences of the regular
run to find it, so a green run means something.

A failure prints its sequence, shrunk until no single step can be dropped, as
an example test to paste into this file. A step is a plain tuple and any of
them can be dropped, because one that makes no sense any more is refused or
does nothing. Shrinking is therefore short and needs no dependency.

The regular run stays under 30 seconds on a laptop. The ``slow`` marker plays
1000 longer sequences from another seed in about two minutes.
"""
from collections import Counter
from contextlib import closing
from itertools import combinations
from pathlib import Path
import random
import tempfile
import uuid

import pytest

from src.cooperation import service as cooperation
from src.cooperation.identity import CooperationIdentity
from src.cooperation.models import PROTOCOL, parse_apply, parse_read, parse_register
from src.cooperation.service import TERMINAL_AGREEMENT_STATES, CooperationService
from src.cooperation.store import Store

SEED, REGULAR, LONG = 1149, (100, 25), (1000, 40)  # how many sequences, of how many steps
RESOURCES = {
    "branch": {"resource_type": "integration_target", "resource_key": "dev", "access": "write"},
    "allowance": {"resource_type": "external_quota", "resource_key": "github.com/acme:copilot", "access": "write"},
}
#: The seconds that protocol.md promises, written out so that a changed constant of the service is noticed: the silence
#: allowed after a call, the time of an acquired or handed unit, and the time to call again after a coordinator start.
SILENCE, UNIT, RECONNECT = 120, 300, 120
#: Why a call may be refused. Any other code is a failure of the service or a malformed call of this test.
REFUSALS = {"claim_conflict", "proposal_expired", "scope_denied", "stale_generation", "stale_revision"}
#: What disturbs the work, and how often relative to each other.
DISTURBANCES = {"recover": 6, "wait": 4, "acquire": 1, "restart": 1, "heartbeat": 1, "ghost": 1, "resend": 1, "cancel": 1}
#: What must have happened in a run, or it would be green for want of trying: calls the service accepted, and situations
#: without which a rule cannot fail.
REACHED = {"acquire", "work", "checkpoint", "report", "release", "propose", "offer", "acknowledge", "handoff", "cancel",
           "recover", "heartbeat", "resend", "completion", "a refused ghost", "a late resend", "a revival",
           "a call after a lapse nobody has seen", "an overdue heartbeat", "live only by call", "live only by unit",
           "live only by handoff", "live only by start", "a handoff some time after the new owner's last call",
           "a handoff after a recovery left consent behind", "a claim after a recovery left consent behind",
           "a try for the branch of a quiet holder", "a try for the branch of a lapsed holder",
           "a try for the allowance of a quiet holder", "a try for the allowance of a lapsed holder"}


class RuleBroken(AssertionError):
    def __init__(self, rule, detail):
        super().__init__(f"{rule}: {detail}")
        self.rule = rule


class UnsyncedStore(Store):
    """The same journal without waiting for the disk after every commit, which only a power cut would need."""
    def connect(self):
        db = super().connect()
        db.execute("PRAGMA synchronous=OFF")
        return db


class Party:
    """One participant as its own client knows it: what the service answered, and what the documents make of that."""
    def __init__(self, name, registered, now):
        self.name, self.id, self.capability = name, registered["participant_id"], registered["capability"]
        self.generation = registered["generation"]
        self.active = True  # as the service last showed it
        self.called = now  # its last accepted call
        self.allowed = {"call": now + SILENCE}  # what allows silence -> until when
        self.held = {}  # claim ID -> claim
        self.checkpoint = None
        self.accepted = []  # (request, answer)

    @property
    def live_until(self):
        return max(self.allowed.values())

    def holds(self, resource):
        return any(claim["resource"]["resource_type"] == RESOURCES[resource]["resource_type"] for claim in self.held.values())


class World:
    """Three participants on one coordinator. A step that makes no sense now is refused or does nothing."""
    def __init__(self, directory):
        (directory / "checkout").mkdir()
        self.directory, self.now, self.reached = directory, 1000.0, Counter()
        self.identity = CooperationIdentity("repository_test", "workspace_test", "checkout_test", str(directory / "checkout"),
                                            "a" * 40, "dev")
        self.agreements = {}  # agreement ID -> {parties, resource, handoff, proposal, state}
        self.consent = {}  # (agreement ID, name) -> generation that consented
        self.cursor = 0
        self.start()

    def gather(self):
        self.parties = {name: self.register(name) for name in "abc"}
        self.names = {party.id: name for name, party in self.parties.items()}
        self.check()

    def start(self):
        self.service = CooperationService(self.directory / "state", clock=lambda: self.now)
        self.service.store = UnsyncedStore(self.directory / "state")
        self.service.start()

    def close(self):
        self.service.close()

    def register(self, name):
        answer = self.service.register(parse_register({
            "protocol": PROTOCOL, "checkout_path": str(self.directory / "checkout"), "task_id": name, "attempt_id": "1",
            "root_task_id": name, "scope": list(RESOURCES.values())}), self.identity)
        assert answer["status"] == "ok", answer
        return Party(name, answer, self.now)

    def read(self):
        answer = self.service.read(parse_read({"protocol": PROTOCOL, "repository_id": self.identity.repository_id,
                                               "cursor": self.cursor, "limit": 100}), self.identity)
        assert answer["status"] == "ok", answer
        self.revision, self.cursor = answer["revision"], answer["snapshot_cursor"]
        return answer

    def apply(self, party, action, generation=None):
        """Send one action and keep what its answer promises; ``generation`` is for a call of a replaced execution."""
        late, kind = self.now > party.live_until, action["kind"]
        if late and party.active:
            self.reached["a call after a lapse nobody has seen"] += 1
        request = parse_apply({
            "protocol": PROTOCOL, "repository_id": self.identity.repository_id, "participant_id": party.id,
            "capability": party.capability, "operation_id": str(uuid.uuid4()), "expected_revision": self.revision,
            "expected_generation": generation or party.generation, "action": action})
        answer = self.service.apply(request, self.identity)
        if generation is not None and answer.get("error") != "stale_generation":
            raise RuleBroken("consent", f"{party.name}'s generation {generation} was replaced, yet its {kind} got {answer}")
        if answer["status"] != "ok":
            if answer["error"] not in REFUSALS:
                raise RuleBroken("refusal", f"{party.name}'s {kind} failed: {answer['error']}, {answer['message']}")
            return answer
        # After its time is over, only a participant that left nothing behind comes back by an ordinary call.
        if late and kind != "recover":
            if party.held:
                raise RuleBroken("ownership", f"{party.name} fell silent with a claim, yet its {kind} was accepted without a recovery")
            self.reached["a revival"] += 1
        renewed = late or kind == "recover"
        if answer["generation"] != party.generation + renewed:
            raise RuleBroken("ownership", f"{party.name} was in generation {party.generation}, and its accepted {kind} "
                                          f"left it in {answer['generation']}")
        party.accepted.append((request, answer))
        party.generation, party.called, self.revision = answer["generation"], self.now, answer["revision"]
        party.allowed = {**({} if renewed else party.allowed), "call": self.now + SILENCE}
        if kind == "acquire":
            party.allowed = {"call": self.now + SILENCE, "unit": self.due(answer["claims"], self.now)}
        return answer

    def due(self, claims, called):
        """The time these claims give their holder, which counts from its own last call."""
        if {claim["checkpoint_due"] for claim in claims} != {called + UNIT}:
            raise RuleBroken("silence", f"a unit of {UNIT} seconds counted from {called} is due at {claims[0]['checkpoint_due']}")
        return called + UNIT

    # What a participant can do. Each step returns the service's answer, or None when there was nothing to send.

    def acquire(self, party, resource, agreement=None):
        for other in self.parties.values():
            if other is not party and other.holds(resource) and other.called < self.now:
                kind = "quiet" if self.now <= other.live_until else "lapsed"
                self.reached[f"a try for the {resource} of a {kind} holder"] += 1
        answer = self.apply(party, {"kind": "acquire", "resources": [RESOURCES[resource]], "work_unit_id": "unit",
                                    "agreement_id": agreement, "checkpoint": {"trigger": "unit done", "max_interval_seconds": UNIT}})
        if answer["status"] == "ok":
            party.held, party.checkpoint = {claim["claim_id"]: claim for claim in answer["claims"]}, None
        return answer

    def work(self, party):
        """Acquire what the newest agreement assigns to this participant, under that agreement."""
        agreement = self.newest(party)
        if agreement is None:
            return None
        self.reached["a claim after a recovery left consent behind"] += self.outdated(agreement)
        answer = self.acquire(party, agreement["resource"], agreement["id"])
        if answer["status"] == "ok":
            self.current_consent(agreement, "a claim under it")
        return answer

    def heartbeat(self, party):
        answer = self.apply(party, {"kind": "heartbeat"})
        self.reached["an overdue heartbeat"] += bool(answer.get("checkpoint_required"))
        return answer

    def checkpoint(self, party, agreement=None):
        name = str(uuid.uuid4())
        answer = self.apply(party, {"kind": "checkpoint", "checkpoint_id": name, "release_ready": True, "agreement_id": agreement,
                                    "checks": [{"name": "tests", "status": "passed"}]})
        if answer["status"] == "ok":
            party.checkpoint = name
        return answer

    def report(self, party):
        """Record a checkpoint toward the newest agreement."""
        agreement = self.newest(party)
        if agreement is None:
            return None
        answer = self.checkpoint(party, agreement["id"])
        if answer["status"] == "ok" and self.consent.get((agreement["id"], party.name)) != party.generation:
            raise RuleBroken("consent", f"a checkpoint toward the agreement was accepted from {party.name}, "
                                        "whose current generation never consented")
        return answer

    def release(self, party):
        if not party.held:
            return None
        answer = self.apply(party, {"kind": "release", "claims": references(party), "reason": "unit done"})
        if answer["status"] == "ok":
            party.held = {}
        return answer

    def propose(self, parties, resource, handoff=False):
        """The first participant proposes to own the resource, or with ``handoff`` to give it to the second."""
        members = [self.parties[name] for name in parties]
        owner = members[1 if handoff else 0]
        agreement = {"id": f"agreement-{len(self.agreements) + 1}", "parties": parties, "resource": resource, "handoff": handoff}
        answer = self.apply(members[0], {
            "kind": "propose", "agreement_id": agreement["id"], "pattern": "handoff" if handoff else "single_writer_reviewers",
            "required_participants": [member.id for member in members],
            "task_bindings": [{"participant_id": member.id, "task_id": member.name, "attempt_id": "1",
                               "generation": member.generation, "contract_revision": None, "parent_id": None} for member in members],
            "terms": {"scope": "one bounded change", "resources": [{**RESOURCES[resource], "owner": owner.id}],
                      "integrator": owner.id, "checkpoint": {"trigger": "unit done", "max_interval_seconds": UNIT},
                      "completion_conditions": ["accepted checks"]}})
        if answer["status"] == "ok":
            self.agreements[agreement["id"]] = {**agreement, "proposal": answer["agreement"], "state": "proposed"}
        return answer

    def offer(self, parties):
        return self.propose(parties, "branch", handoff=True)

    def acknowledge(self, party, agreement=None):
        """Consent to the newest agreement; a new owner accepts the old owner's checkpoint once there is one."""
        agreement = agreement or self.newest(party)
        if agreement is None:
            return None
        old, new = agreement["parties"][:2]
        offered = self.parties[old].checkpoint if agreement["handoff"] and party.name == new else None
        answer = self.apply(party, {
            "kind": "acknowledge", "agreement_id": agreement["id"], "accepted_checkpoint": offered,
            "proposal_revision": agreement["proposal"]["proposal_revision"], "terms_digest": agreement["proposal"]["terms_digest"]})
        if answer["status"] == "ok":
            self.consent[agreement["id"], party.name] = party.generation
            if answer["agreement"]["state"] != "proposed":
                self.current_consent(agreement, "the agreement")
        return answer

    def handoff(self, party):
        """Give the held claim to the second party of the newest agreement."""
        agreement = self.newest(party)
        if agreement is None or not agreement["handoff"] or not party.held or party.checkpoint is None:
            return None
        new = self.parties[agreement["parties"][1]]
        self.reached["a handoff after a recovery left consent behind"] += self.outdated(agreement)
        answer = self.apply(party, {
            "kind": "handoff", "claims": references(party), "old_owner": party.id, "new_owner": new.id,
            "old_generation": party.generation, "new_generation": new.generation, "checkpoint_id": party.checkpoint,
            "agreement_id": agreement["id"]})
        if answer["status"] == "ok":
            self.current_consent(agreement, "a handoff under it")
            party.held, new.held = {}, {claim["claim_id"]: claim for claim in answer["claims"]}
            self.reached["a handoff some time after the new owner's last call"] += self.now > new.called
            new.checkpoint, new.allowed["handoff"] = None, self.due(answer["claims"], new.called)
        return answer

    def cancel(self, party, agreement=None):
        agreement = agreement or self.newest(party)
        return agreement and self.apply(party, {"kind": "cancel", "agreement_id": agreement["id"], "reason": "changed plan"})

    def recover(self, party):
        self.read()  # a recovery needs the exact revision, which a lapse nobody has seen yet will move
        answer = self.apply(party, {
            "kind": "recover", "service_epoch": self.service.epoch, "previous_generation": party.generation,
            "execution_evidence": {"kind": "stopped", "reference": "exit receipt", "execution_id": "execution"},
            "reconciliation": {"checkpoint_id": party.checkpoint, "inspected": True, "summary": "inspected"},
            "claims": references(party)})
        if answer["status"] != "ok":
            raise RuleBroken("way out", f"{party.name} could not recover: {answer}")
        party.held, party.checkpoint = {}, None
        return answer

    def ghost(self, party, action):
        """A call of the execution that this participant's last recovery or revival replaced."""
        if party.generation == 1:
            return None
        self.reached["a refused ghost"] += 1
        return self.apply(party, {"heartbeat": {"kind": "heartbeat"},
                                  "checkpoint": {"kind": "checkpoint", "checkpoint_id": str(uuid.uuid4()), "release_ready": True},
                                  "acquire": {"kind": "acquire", "resources": [RESOURCES["branch"]], "work_unit_id": "unit",
                                              "checkpoint": {"trigger": "unit done"}}}[action], generation=party.generation - 1)

    def resend(self, party, back):
        """Send one of this participant's last accepted calls again."""
        if len(party.accepted) < back:
            return None
        request, first = party.accepted[-back]
        before = self.read()
        again, after = self.service.apply(request, self.identity), self.read()
        if again != first or {**after, "events": []} != {**before, "events": []}:
            raise RuleBroken("resend", f"{party.name} sent its {request.action.kind} again and got {again}")
        self.reached["a late resend"] += self.now > party.called
        return again

    def wait(self, seconds):
        self.now += seconds

    def restart(self, away):
        self.service.close()
        self.now += away
        self.start()
        for party in self.parties.values():
            if party.active:  # the time away was not its silence
                party.allowed["start"] = self.now + RECONNECT

    # What must hold.

    def newest(self, party):
        return next((agreement for agreement in reversed(self.agreements.values()) if party.name in agreement["parties"]), None)

    def keeper_of_the_allowance(self):
        holders = [party for party in self.parties.values() if party.holds("allowance")]
        owners = [self.parties[agreement["parties"][0]] for agreement in reversed(self.agreements.values())
                  if agreement["resource"] == "allowance" and agreement["state"] not in {"proposed", *TERMINAL_AGREEMENT_STATES}]
        return next(iter(holders + owners), None)

    def left_behind(self, agreement):
        return [name for name in agreement["parties"] if self.consent.get((agreement["id"], name)) != self.parties[name].generation]

    def outdated(self, agreement):
        """Everybody consented, and then somebody recovered."""
        return all((agreement["id"], name) in self.consent for name in agreement["parties"]) and bool(self.left_behind(agreement))

    def current_consent(self, agreement, what):
        left = self.left_behind(agreement)
        if left:
            raise RuleBroken("consent", f"{what} was accepted although {', '.join(left)} recovered after consenting, "
                                        "or never consented")

    def check(self):
        seen = self.read()
        shown = {self.names[participant["participant_id"]]: participant for participant in seen["participants"]}
        for name, party in self.parties.items():
            party.active = shown[name]["status"] == "active"
            if party.active != (self.now <= party.live_until):
                raise RuleBroken("silence", f"{name} is {shown[name]['status']} ({shown[name]['reason']}) at {self.now}, "
                                            f"although its last answers allow silence until {party.live_until}")
            if shown[name]["last_seen"] != party.called:
                raise RuleBroken("silence", f"the last accepted call of {name} was at {party.called}, but its silence counts "
                                            f"from {shown[name]['last_seen']}")
            left = [why for why, until in party.allowed.items() if self.now <= until]
            if len(left) == 1:
                self.reached[f"live only by {left[0]}"] += 1
            held = {claim["claim_id"] for claim in seen["claims"] if claim["participant_id"] == party.id}
            if held != set(party.held) or shown[name]["generation"] != party.generation:
                raise RuleBroken("ownership", f"{name} holds {len(held)} claims in generation {shown[name]['generation']}, but its own "
                                              f"calls left it {len(party.held)} in generation {party.generation}")
        live = {name for name, party in self.parties.items() if party.active}
        for one, other in combinations(seen["claims"], 2):
            holders = {self.names[claim["participant_id"]] for claim in (one, other)}
            if one["resource"] == other["resource"] and (one["resource"]["resource_type"] == "integration_target" or holders <= live):
                raise RuleBroken("exclusion", f"{' and '.join(sorted(holders))} both hold {one['resource']['resource_key']}")
        for agreement in seen["agreements"]:
            known = self.agreements[agreement["agreement_id"]]
            if agreement["state"] == "completed" != known["state"]:
                self.current_consent(known, "completion")
                self.reached["completion"] += 1
            known["state"] = agreement["state"]

    def way_out(self):
        """Every participant can still get every resource, with allowed actions alone."""
        self.check()
        everybody = list(self.parties.values())

        def expect(answer, what):
            if answer["status"] != "ok":
                raise RuleBroken("way out", f"{what}: {answer['error']}, {answer['message']}")

        def each_can_use(resource, parties=everybody):
            for party in parties:
                expect(self.acquire(party, resource), f"nobody holds the {resource}, yet {party.name} cannot acquire it")
                expect(self.checkpoint(party), f"{party.name} cannot finish its unit")
                expect(self.release(party), f"{party.name} cannot release the {resource}")

        # One crash must not freeze an allowance for everybody: its holder, or the one it is assigned to, never comes back.
        gone = self.keeper_of_the_allowance() or everybody[-1]
        others = [party for party in everybody if party is not gone]
        self.now = max(self.now, gone.live_until + 1)
        for party in others:
            self.recover(party)
        each_can_use("allowance", others)
        self.recover(gone)
        # A recovery leaves consent behind, so no agreement assigns an allowance any more, and none has to be
        # cancelled for it. A branch stays assigned until its agreement is.
        each_can_use("allowance")
        for agreement in self.agreements.values():
            waiting = list(agreement["parties"]) if agreement["state"] == "proposed" else []
            while waiting:  # the last consent is refused while another one is left behind, so go round again
                answers = {name: self.acknowledge(self.parties[name], agreement) for name in waiting}
                refused = [name for name in waiting if answers[name]["status"] != "ok"]
                if any(answers[name]["error"] in ("claim_conflict", "proposal_expired") for name in refused):
                    break
                if refused == waiting:
                    expect(answers[refused[0]], f"{', '.join(refused)} can never consent to the open proposal again")
                waiting = refused
        self.check()
        for agreement in self.agreements.values():
            if agreement["state"] not in TERMINAL_AGREEMENT_STATES:
                expect(self.cancel(self.parties[agreement["parties"][0]], agreement), "an open agreement cannot be cancelled")
        each_can_use("branch")
        self.check()


def references(party):
    return [{"claim_id": claim["claim_id"], "expected_revision": claim["revision"]} for claim in party.held.values()]


def play(tmp_path, steps, reached=None):
    """Run the steps on a fresh coordinator, check every rule on the way and the way out at the end; return the outcomes.

    No check follows a ``wait``: a look at the journal records every lapse, and then no call would ever be the first to
    meet one.
    """
    outcomes = []
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory, closing(World(Path(directory))) as world:
        world.gather()
        for kind, *arguments in steps:
            if kind not in ("propose", "offer", "wait", "restart"):
                arguments[0] = world.parties[arguments[0]]
            answer = getattr(world, kind)(*arguments)
            outcomes.append("nothing" if answer is None else answer.get("error", "ok"))
            world.reached[kind] += outcomes[-1] == "ok"
            if kind != "wait":
                world.check()
        world.way_out()
        if reached is not None:
            reached.update(world.reached)
    return outcomes


def course(rng):
    """One piece of work as cooperating participants would do it, with nothing in its way."""
    one, two, three = rng.sample("abc", 3)
    resource = rng.choice(list(RESOURCES))
    kind = rng.choice(("unit", "long unit", "pause", "agreement", "agreement", "handoff", "handoff"))
    if kind == "unit":
        return [("acquire", one, resource), ("checkpoint", one), ("release", one)]
    if kind == "long unit":  # as a claim on an allowance is held through a review, past the time of its unit
        return [("acquire", one, resource), *[("wait", 110), ("acquire", two, resource), ("heartbeat", one)] * 3,
                ("checkpoint", one), ("release", one)]
    if kind == "pause":  # back after a long silence with an ordinary call, sometimes still holding its claim
        return [("acquire", one, resource), ("checkpoint", one), *rng.choice(([], [("release", one)])), ("wait", 310),
                ("heartbeat", one), ("ghost", one, "heartbeat")]
    parties = one + two + rng.choice(("", three))
    consents = [("acknowledge", name) for name in rng.sample(parties, len(parties))]
    if rng.random() < 0.3:  # and one of them recovers before anybody acts on the agreement
        consents.append(("recover", rng.choice(parties)))
    reports = [("report", name) for name in rng.sample(parties, len(parties))]
    if kind == "agreement":
        return [("propose", parties, resource), *consents, ("work", one), *reports, ("release", one)]
    return [("acquire", one, "branch"), ("offer", parties), ("checkpoint", one), *consents,
            *rng.choice(([], [("wait", 60)])), ("handoff", one), *rng.choice(([], [("wait", 130)])), ("checkpoint", two),
            ("release", two)]


def disturbance(rng):
    kind = rng.choices(list(DISTURBANCES), DISTURBANCES.values())[0]
    if kind == "restart":
        return [(kind, rng.choice((0, 60, 200)))]
    if kind == "resend":
        return [*rng.choice(([], [("wait", 60)])), (kind, rng.choice("abc"), rng.choice((1, 2, 3)))]
    if kind == "wait":
        seconds, back = rng.choice((60, 130, 310)), rng.sample("abc", rng.choice((1, 2)))
        if seconds <= SILENCE:
            return [(kind, seconds)]
        # After a long silence somebody may just go on, some come back, or all that follows is refused, and one of those
        # takes what a silent one may hold.
        early = rng.choice(([], [(rng.choice(("heartbeat", "checkpoint")), rng.choice("abc"))]))
        return [(kind, seconds), *early, *(("recover", name) for name in back), ("acquire", back[0], rng.choice(list(RESOURCES)))]
    extra = {"acquire": list(RESOURCES), "ghost": ("heartbeat", "checkpoint", "acquire")}.get(kind)
    return [(kind, rng.choice("abc"), *([rng.choice(extra)] if extra else []))]


def random_sequence(rng, length):
    """One course of work at a time or two interleaved, with a disturbance in about every fifth place."""
    steps, running = [], [course(rng) for _ in range(rng.choice((1, 2)))]
    while len(steps) < length:
        if rng.random() < 0.2:
            steps += disturbance(rng)
            continue
        number = rng.randrange(len(running))
        steps.append(running[number].pop(0))
        running[number] = running[number] or course(rng)
    return steps


def random_sequences(seed, count, length):
    rng = random.Random(seed)
    return [random_sequence(rng, length) for _ in range(count)]


def broken(tmp_path, steps, reached=None):
    """What goes wrong in these steps: a broken rule, or any error the service itself raises."""
    try:
        play(tmp_path, steps, reached)
    except Exception as error:
        return error
    return None


def rule(error):
    return error and getattr(error, "rule", type(error).__name__)


def shrink(steps, still_breaks):
    """Drop runs of steps, long ones first, and third parties of proposals, until nothing can go."""
    size = max(1, len(steps) // 2)
    while True:
        start, before = 0, steps
        while start < len(steps):
            shorter = steps[:start] + steps[start + size:]
            if still_breaks(shorter):
                steps = shorter
            else:
                start += size
        for number, (kind, *arguments) in enumerate(steps):
            if kind in ("propose", "offer") and len(arguments[0]) > 2:
                smaller = [*steps[:number], (kind, arguments[0][:2], *arguments[1:]), *steps[number + 1:]]
                steps = smaller if still_breaks(smaller) else steps
        if size == 1 and steps == before:
            return steps
        size = max(1, size // 2)


def first_broken(tmp_path, sequences, reached=None):
    """The first sequence that goes wrong, shrunk while it goes wrong the same way, and its error."""
    for steps in sequences:
        error = broken(tmp_path, steps, reached)
        if error:
            steps = shrink(steps, lambda shorter: rule(broken(tmp_path, shorter)) == rule(error))
            return steps, broken(tmp_path, steps)
    return None


def example(steps):
    return "def test_example(tmp_path):\n    play(tmp_path, [\n" + "".join(f"        {step!r},\n" for step in steps) + "    ])\n"


def check_sequences(tmp_path, seed, count, length):
    reached = Counter()
    found = first_broken(tmp_path, random_sequences(seed, count, length), reached)
    if found:
        steps, error = found
        pytest.fail(f"seed {seed}, {error!r}\nThe steps, after which play() checks the way out:\n\n{example(steps)}", pytrace=False)
    assert not REACHED - set(+reached), f"these sequences never got to {REACHED - set(+reached)}: {reached}"


def test_random_sequences_keep_every_rule(tmp_path):
    check_sequences(tmp_path, SEED, *REGULAR)


@pytest.mark.slow
def test_many_long_random_sequences_keep_every_rule(tmp_path):
    check_sequences(tmp_path, SEED + 1, *LONG)


def test_one_seed_gives_one_sequence_with_one_outcome(tmp_path):
    first, second = (random_sequences(SEED, 5, 25) for _ in range(2))
    assert first == second != random_sequences(SEED + 1, 5, 25)
    assert [play(tmp_path, steps) for steps in first] == [play(tmp_path, steps) for steps in second]


def without_the_unit_window(patch):
    """#628, 0613b00f: a holder was suspected 120 seconds after its last call, before the checkpoint time it was given."""
    patch.setattr(cooperation, "_live_until", lambda participant, windows:
                  participant["last_seen"] + cooperation.HEARTBEAT_DEADLINE_SECONDS)


def without_the_generation_of_an_assignment(patch):
    """7d85d867: an allowance stayed assigned to a recovered owner, so nobody else got it until the agreement was cancelled."""
    patch.setattr(cooperation, "_stale_assignment", lambda holder, resource, agreement, now, windows:
                  resource["resource_type"] == "external_quota" and holder is not None
                  and cooperation._lapsed_holder(holder, now, windows))


def without_renewable_consent(patch):
    """41acf88e: two parties that recovered after consenting each waited for the other to consent again first."""
    check = CooperationService._check_bindings

    def before(self, db, subject, action, bindings, stage):
        if stage == "acknowledge":
            for (name,) in db.execute("SELECT participant_id FROM acknowledgements WHERE agreement_id=? AND proposal_revision=?",
                                      (action["agreement_id"], action["proposal_revision"])).fetchall():
                generation = self._participant(db, subject["repository_id"], name)["generation"]
                if name != subject["participant_id"] and bindings[name]["generation"] != generation:
                    raise cooperation.CooperationError("stale_generation", "A party that consented has recovered")
        return check(self, db, subject, action, bindings, stage)
    patch.setattr(CooperationService, "_check_bindings", before)


def without_consent_for_a_checkpoint(patch):
    """#901, dffb854f: a checkpoint counted toward an agreement its author had left behind by recovering."""
    check = CooperationService._check_bindings
    patch.setattr(CooperationService, "_check_bindings", lambda self, db, subject, action, bindings, stage:
                  None if stage == "commit" and len(bindings) == 1 else check(self, db, subject, action, bindings, stage))


@pytest.mark.parametrize("undo, broken_rule, longest", [
    (without_the_unit_window, "silence", 2),
    (without_the_generation_of_an_assignment, "way out", 3),
    (without_renewable_consent, "way out", 3),
    (without_consent_for_a_checkpoint, "consent", 5),
])
def test_an_undone_fix_is_found_again(tmp_path, monkeypatch, undo, broken_rule, longest):
    with monkeypatch.context() as patch:
        undo(patch)
        found = first_broken(tmp_path, random_sequences(SEED, *REGULAR))
        assert found, "the regular sequences no longer find this undone fix"
        steps, error = found
        assert rule(error) == broken_rule and len(steps) <= longest, f"{error}\n{example(steps)}"
        pasted = {"play": play}
        exec(example(steps), pasted)  # what a failure prints runs as it stands
        with pytest.raises(RuleBroken, match=broken_rule):
            pasted["test_example"](tmp_path)
    pasted["test_example"](tmp_path)  # and the fix is all it takes

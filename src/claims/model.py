"""How a claim's verdicts become a confidence: the exact two-state Bayes filter.

A claim is true or false now, and it can change by a jump: the code it describes is
edited, the service it describes is reconfigured. Its verdicts come from routes that
fail together when they share a cause, so the filter tracks, next to the claim's
truth ``theta``, one hidden reading ``z_f`` per family of routes: what that family
as a whole would say about the claim now. A route reads its family's reading with
its own accuracy ``b``; the family reads the truth with its common-mode accuracy
``c``. The belief is a distribution over the 2 ** (families + 1) combinations of
``theta`` and the readings, and the filter is the forward recursion of that hidden
Markov model:

* predict: the truth switches at ``lambda`` per day in either direction (the
  claim's volatility), and at every switch the readings are drawn afresh, each
  correct with probability ``c``. Over ``dt`` days a combination keeps its readings
  only if no switch happened, ``exp(-lambda * dt)``; otherwise the readings are
  fresh for whichever truth the switches ended on. The kernel is exact for any
  split of time: two predicts of seven days equal one of fourteen;
* update: a verdict multiplies every combination by ``b`` when it agrees with its
  family's reading and by ``1 - b`` when it does not, then the belief is normalised.
  A verdict is folded at the moment its evidence speaks of, which may be earlier than
  the verdict. Evidence in order is exact that way. Evidence older than what is already
  folded reads with a smaller ``b`` (``evidence_accuracy``) and adds no more than its
  family could have known then (``_bounded``): only its weight changes, never the past.

It is exact under its model. Two consequences are the point of it:

* Agreeing verdicts of one family cannot push the claim's log-odds above
  ``logit(c)`` of that family, however many there are: verifiers built on similar
  models fail together (the plan's coincident-failure measurement, z = 29.2).
  Confidence beyond that needs a second, independent family.
* A verdict that the belief made unlikely, predictive probability below
  ``1 / (1 + GATE)``, is a contradiction: the claim is ``contested`` until a later
  verdict is not surprising. A contradiction is a reason to validate again, never a
  verdict by itself; the update itself is exact and needs no special case.

The Kalman filter in ``src.estimation`` is the Gaussian special case of the same
predict-update recursion. For a binary claim it was measured worse: on 3000
simulated claims the Brier score was 0.0109 for this filter, 0.0136 for a Kalman
filter on the indicator scale and 0.025 to 0.047 for one on log-odds readings.

Every number below is a prior chosen for this design, not a measured accuracy;
docs/verifier-accuracy-measurement.md designs the measurement that would replace the
model and execution entries of FAMILIES and the V2 and V3 entries of ROUTES (step 8 of
the reliability plan's order of work); the owner family, V1 and V4 keep their priors.
VOLATILITY is a property of claims, not of verifiers, and needs a different measurement.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
import math

SECONDS_PER_DAY = 86_400.0
LEVEL_ORDER = ("V1", "V2", "V3", "V4")
IMPORTANCE_ORDER = ("routine", "load_bearing", "critical")
VOLATILITY_ORDER = ("stable", "normal", "volatile")
VERDICTS = ("confirmed", "refuted")


@dataclass(frozen=True)
class Route:
    """A verification level: the family it belongs to and its own accuracy ``b``."""

    family: str
    accuracy: float


@dataclass(frozen=True)
class Need:
    """What reuse at an importance level requires: a confirming level and a confidence."""

    level: str
    confidence: float


# Families of routes that fail together, with their common-mode accuracy c.
FAMILIES = {
    "model": 0.97,       # a language model reading a source or reviewing: V1 and V3 share it
    "execution": 0.98,   # a command, test or call whose output was seen: V2
    "owner": 0.99,       # the owner accepted it and it held: V4
}
FAMILY_ORDER = tuple(FAMILIES)
# The thread-close verification levels. V0 (the model's own words) validates nothing.
ROUTES = {
    "V1": Route(family="model", accuracy=0.85),      # a source was read and supports it
    "V2": Route(family="execution", accuracy=0.95),  # a command, test or call produced it
    "V3": Route(family="model", accuracy=0.97),      # an independent fresh-context check
    "V4": Route(family="owner", accuracy=0.99),      # the owner accepted it and it held
}
# The importance levels of plan layer 7: the level each needs (one route-different
# check for load_bearing, an independent one for critical) and the confidence reuse needs.
NEEDS = {
    "routine": Need(level="V1", confidence=0.75),
    "load_bearing": Need(level="V2", confidence=0.85),
    "critical": Need(level="V3", confidence=0.95),
}
# Rate per day at which the claim's truth switches, in either direction. Confidence relaxes
# towards 1/2 with a half-life of ln 2 / (2 * rate): about a year, six weeks and two days.
VOLATILITY = {
    "stable": 1.0 / 730.0,   # a published standard, a released API
    "normal": 1.0 / 120.0,   # a constant, a signature or a setting in an active repository
    "volatile": 1.0 / 7.0,   # counts, states, open pull requests, anything that moves daily
}
PRIOR = 0.5
# The 0.99 quantile of chi-square with one degree of freedom, the plan's gate. A verdict
# whose predictive probability is below 1 / (1 + GATE), about 0.131, is a contradiction.
GATE = 6.634896601021214
SURPRISE = 1.0 / (1.0 + GATE)
# A claim is decided either way past this confidence: supported above, refuted below 1 - it.
DECIDED = NEEDS["routine"].confidence

Cell = tuple[int, ...]  # (theta, z_model, z_execution, z_owner)
_CELLS: tuple[Cell, ...] = tuple(product((1, 0), repeat=len(FAMILY_ORDER) + 1))


def route_accuracy(level: str) -> float:
    """One verdict's accuracy on its own: ``c * b + (1 - c) * (1 - b)``."""
    route = ROUTES[level]
    c = FAMILIES[route.family]
    return c * route.accuracy + (1.0 - c) * (1.0 - route.accuracy)


def _fresh(theta: int) -> dict[Cell, float]:
    """The readings given the truth: each family reads it right with probability ``c``."""
    weights = {}
    for cell in _CELLS:
        if cell[0] != theta:
            continue
        weight = 1.0
        for index, family in enumerate(FAMILY_ORDER, start=1):
            c = FAMILIES[family]
            weight *= c if cell[index] == theta else 1.0 - c
        weights[cell] = weight
    return weights


def prior_belief(p: float = PRIOR) -> dict[Cell, float]:
    belief = {cell: p * weight for cell, weight in _fresh(1).items()}
    belief.update({cell: (1.0 - p) * weight for cell, weight in _fresh(0).items()})
    return belief


def truth(belief: dict[Cell, float]) -> float:
    """``P(theta = 1)``: the claim's confidence."""
    return sum(weight for cell, weight in belief.items() if cell[0] == 1)


def predict(belief: dict[Cell, float], days: float, rate: float) -> dict[Cell, float]:
    """Carry the belief ``days`` forward; the truth switches at ``rate`` per day either way.

    With ``k`` switches in the interval a Poisson count: none keeps the combination as
    it is (``exp(-rate * days)``); an odd number ends on the other truth, an even
    number of at least two on the same one, and either way with fresh readings.
    """
    if days <= 0:
        return dict(belief)
    none = math.exp(-rate * days)
    odd = 0.5 * (1.0 - math.exp(-2.0 * rate * days))
    even_after_switching = 1.0 - odd - none
    true_mass = truth(belief)
    false_mass = 1.0 - true_mass
    fresh_true, fresh_false = _fresh(1), _fresh(0)
    carried = {}
    for cell, weight in belief.items():
        if cell[0] == 1:
            arriving = fresh_true[cell] * (true_mass * even_after_switching + false_mass * odd)
        else:
            arriving = fresh_false[cell] * (false_mass * even_after_switching + true_mass * odd)
        carried[cell] = weight * none + arriving
    return carried


def evidence_accuracy(level: str, evidence_days: float, rate: float) -> float:
    """A route's accuracy ``b`` for evidence ``evidence_days`` older than the filter's time.

    Such evidence read the claim as it was then, and the claim has switched since at
    ``rate`` per day, so as a reading of the claim at the filter's time it relaxes
    towards a coin flip the way an unchecked confidence does (``aged``). It is an
    approximation that never moves the filter's time back, which exact smoothing could
    not do without recomputing the history, and it is used only for evidence that comes
    late: evidence in order is folded at its own moment, with the route's full accuracy.
    The relaxed ``b`` alone is not enough: repeated verdicts average a route's noise away
    whatever ``b`` is, so ``_bounded`` limits what they add together.
    """
    return aged(ROUTES[level].accuracy, evidence_days, rate)


def decides_alone(level: str, evidence_days: float, rate: float) -> bool:
    """Whether a verdict would decide a claim by itself, on evidence ``evidence_days`` late.

    One that would not is too old to carry a verdict's consequences: it still moves the
    belief by its small weight, but it changes nothing of what stands besides the belief
    (``_Standing``): the contradiction, the levels and families, the end of validity.
    """
    return aged(route_accuracy(level), evidence_days, rate) >= DECIDED


def _likelihood(cell: Cell, confirmed: bool, level: str, accuracy: float) -> float:
    reading = cell[1 + FAMILY_ORDER.index(ROUTES[level].family)]
    return accuracy if (reading == 1) == confirmed else 1.0 - accuracy


def update(belief: dict[Cell, float], confirmed: bool, level: str, evidence_days: float = 0.0,
           rate: float = 0.0) -> tuple[dict[Cell, float], float]:
    """Fold in one verdict: the new belief and the verdict's predictive probability.

    ``evidence_days`` is how much older the evidence is than the filter's time, and
    ``rate`` the volatility the verdict states; together they discount the route
    (``evidence_accuracy``). Evidence in order has no such gap.
    """
    accuracy = evidence_accuracy(level, evidence_days, rate)
    weighted = {cell: weight * _likelihood(cell, confirmed, level, accuracy) for cell, weight in belief.items()}
    evidence = sum(weighted.values())
    return {cell: weight / evidence for cell, weight in weighted.items()}, evidence


def aged(p: float, days: float, rate: float) -> float:
    """``P(true)`` after ``days`` without a verdict: it relaxes towards 1/2."""
    return 0.5 + (p - 0.5) * math.exp(-2.0 * rate * max(0.0, days))


def _given_reading(belief: dict[Cell, float], level: str, reading: int) -> float:
    """``P(theta = 1)`` if the family of ``level`` certainly read ``reading`` now.

    It is the most that any number of fresh verdicts of that family could establish,
    given everything else the belief holds.
    """
    index = 1 + FAMILY_ORDER.index(ROUTES[level].family)
    mass = sum(weight for cell, weight in belief.items() if cell[index] == reading)
    if mass <= 0.0:
        return truth(belief)  # that reading is ruled out already: nothing to condition on
    return sum(weight for cell, weight in belief.items() if cell[index] == reading and cell[0] == 1) / mass


def _bounded(before: dict[Cell, float], after: dict[Cell, float], confirmed: bool, level: str,
             evidence_days: float, rate: float) -> dict[Cell, float]:
    """Keep a verdict on late evidence from adding more than its family could have known then.

    The limit is ``aged(_given_reading(...))``: what the family's reading would establish
    at the filter's time, relaxed for how late the evidence is. A late verdict moves the
    confidence at most to that, or leaves it where it was when it is already past it, by
    mixing the belief before and after. So any number of late verdicts of one family stop
    where that family's certain reading, that long ago, would leave the claim, instead of
    climbing to the family's cap as verdicts in order do. With ``evidence_days`` at zero
    there is nothing to bound: the update is the filter's own.

    It is a bound, not smoothing. The whole conditional is aged, including what newer
    verdicts of other families established, so a late verdict adds nothing once that
    aged value is at or below the confidence held. It leans towards a fresh check without
    guaranteeing it: a late refutation weighs less than it would have in its place.
    """
    if evidence_days <= 0:
        return after
    held, moved = truth(before), truth(after)
    limit = aged(_given_reading(before, level, 1 if confirmed else 0), evidence_days, rate)
    limit = max(held, limit) if confirmed else min(held, limit)
    if (moved <= limit) if confirmed else (moved >= limit):
        return after
    share = (limit - held) / (moved - held)
    return {cell: share * after[cell] + (1.0 - share) * weight for cell, weight in before.items()}


def days_until_below(p: float, threshold: float, rate: float) -> float | None:
    """Days until ``aged(p)`` falls to ``threshold`` (above 1/2); 0 if it is already there.

    From ``aged``: ``t = ln((p - 1/2) / (threshold - 1/2)) / (2 * rate)``.
    """
    if p <= threshold:
        return 0.0
    if rate <= 0 or threshold <= 0.5:
        return None  # it only approaches 1/2, so a bound at or below 1/2 is never crossed
    return math.log((p - 0.5) / (threshold - 0.5)) / (2.0 * rate)


@dataclass(frozen=True)
class Verdict:
    """One recorded verdict, as the filter needs it."""

    at: float
    verdict: str
    level: str
    volatility: str
    importance: str
    # The moment the evidence speaks of, when the verdict gave one: the filter folds the
    # verdict there (``evidence_time``), not at ``at``.
    evidence_at: float | None = None
    # The moment after which the verdict no longer vouches for the claim.
    valid_until: float | None = None

    @property
    def evidence_time(self) -> float:
        """The moment the evidence speaks of: its date when it has an earlier one, else ``at``."""
        return self.at if self.evidence_at is None else min(self.at, self.evidence_at)


@dataclass(frozen=True)
class Assessment:
    """The filtered state of one claim as of ``as_of``."""

    confidence: float
    settled: float
    state: str
    level: str | None
    families: tuple[str, ...]
    importance: str
    usable_for: tuple[str, ...]
    revalidate_at: float | None
    contested: bool
    surprise: float
    checks: int
    confirmed: int
    refuted: int
    last_verdict: str
    last_at: float
    as_of: float
    # The moment the newest verdict's evidence speaks of; the end of validity that stands
    # after all verdicts; and whether ``as_of`` is at or past that end.
    evidence_at: float | None = None
    valid_until: float | None = None
    expired: bool = False
    # Whether the newest verdict itself raised the contradiction that ``contested`` reports.
    contradicted: bool = False


@dataclass(frozen=True)
class _Grant:
    """What one confirmation gives reuse: its level and family, no longer than its own end."""

    level: str
    family: str
    until: float | None

    def holds(self, now: float) -> bool:
        return self.until is None or now < self.until


@dataclass
class _Standing:
    """What a claim's verdicts leave standing besides the belief.

    That is the contradiction, the grants that reuse rests on and the end of validity. One
    rule governs them: old evidence can take reuse away, but it cannot give back what was
    taken after it was read. A verdict too old to decide a claim alone changes none of
    them. A deciding one raises a contradiction when it is surprising, and a refutation
    takes the grants away; but it clears a contradiction, grants after a refutation or
    passes an end only when its evidence is not older than the evidence of that
    contradiction or refutation, or than that end. A verdict folded in its place, on
    evidence in order, meets all three by construction.

    The end of validity is the claim's: the newest stated one, standing until a deciding
    verdict states another or rests on evidence from after it. Passing it takes the
    earlier grants away, so levels are earned anew, and a grant never outlasts its own
    verdict's end, so a weaker check cannot extend what a stronger one limited.
    """

    grants: list[_Grant] = field(default_factory=list)
    contested: bool = False
    contradicted: bool = False
    # The evidence times of the standing contradiction and of the newest deciding refutation.
    contested_at: float = -math.inf
    refuted_at: float = -math.inf
    valid_until: float | None = None

    def apply(self, verdict: Verdict, surprising: bool, deciding: bool) -> None:
        self.contradicted = deciding and surprising
        if not deciding:
            return
        evidence_time = verdict.evidence_time
        if surprising:
            self.contested, self.contested_at = True, max(self.contested_at, evidence_time)
        elif evidence_time >= self.contested_at:
            self.contested = False
        if self.valid_until is not None and evidence_time >= self.valid_until:
            self.grants, self.valid_until = [], None
        if verdict.valid_until is not None:
            self.valid_until = verdict.valid_until
        if verdict.verdict != "confirmed":
            # Only confirmations on evidence since this refutation's count for reuse: ``assess``
            # keeps a late one that is older from deciding anything.
            self.grants, self.refuted_at = [], max(self.refuted_at, evidence_time)
        else:
            self.grants.append(_Grant(verdict.level, ROUTES[verdict.level].family, verdict.valid_until))

    def level(self, now: float) -> str | None:
        """The strongest level among the grants that hold at ``now``."""
        held = [grant.level for grant in self.grants if grant.holds(now)]
        return max(held, key=LEVEL_ORDER.index) if held else None

    def families(self, now: float) -> tuple[str, ...]:
        return tuple(dict.fromkeys(grant.family for grant in self.grants if grant.holds(now)))

    def level_until(self, needed: str, now: float) -> float | None:
        """When the grants that give ``needed`` at ``now`` end; None while one of them has no end."""
        ends = [grant.until for grant in self.grants if grant.holds(now) and _at_least(grant.level, needed)]
        return None if not ends or None in ends else max(ends)


def _at_least(level: str | None, needed: str) -> bool:
    return level is not None and LEVEL_ORDER.index(level) >= LEVEL_ORDER.index(needed)


def assess(verdicts: list[Verdict], now: float) -> Assessment:
    """Filter ``verdicts`` (oldest first) and carry the result to ``now``."""
    if not verdicts:
        raise ValueError("a claim has at least one verdict")
    verdicts = sorted(verdicts, key=lambda verdict: verdict.at)  # stable: same-time verdicts keep their order
    belief = prior_belief()
    at = verdicts[0].evidence_time  # the filter's time: the newest evidence folded so far
    volatility = verdicts[0].volatility
    standing = _Standing()
    importance = "routine"
    predictive = 1.0
    confirmed = refuted = 0
    for verdict in verdicts:
        # A verdict is folded at the moment its evidence speaks of. When that is not before
        # the filter's time, the belief is carried there and the verdict applied in full,
        # which is exact: the claim reads as if the verdict had been recorded on time.
        # Evidence older than what is already folded cannot be put in its place without
        # recomputing the history; it is applied late, discounted and bounded for the gap.
        belief = predict(belief, (verdict.evidence_time - at) / SECONDS_PER_DAY, VOLATILITY[volatility])
        at = max(at, verdict.evidence_time)
        late_days = (at - verdict.evidence_time) / SECONDS_PER_DAY
        agrees = verdict.verdict == "confirmed"
        own_rate = VOLATILITY[verdict.volatility]
        updated, predictive = update(belief, agrees, verdict.level, late_days, own_rate)
        # A late confirmation whose evidence is older than a refutation's was answered by that
        # refutation already: it is counted, and gives nothing back.
        answered = late_days > 0 and agrees and verdict.evidence_time < standing.refuted_at
        if not answered:
            belief = _bounded(belief, updated, agrees, verdict.level, late_days, own_rate)
        standing.apply(verdict, surprising=predictive < SURPRISE,
                       deciding=not answered and decides_alone(verdict.level, late_days, own_rate))
        volatility = verdict.volatility
        if IMPORTANCE_ORDER.index(verdict.importance) > IMPORTANCE_ORDER.index(importance):
            importance = verdict.importance
        confirmed += agrees
        refuted += not agrees
    rate = VOLATILITY[volatility]
    settled = truth(belief)
    now = max(now, at)
    confidence = aged(settled, (now - at) / SECONDS_PER_DAY, rate)
    contested, valid_until = standing.contested, standing.valid_until
    level = standing.level(now)
    if contested:
        state = "contested"
    elif confidence >= DECIDED:
        state = "supported"
    elif confidence <= 1.0 - DECIDED:
        state = "refuted"
    elif settled >= DECIDED or settled <= 1.0 - DECIDED:
        state = "stale"  # decided at its last verdict; time alone moved it out
    else:
        state = "uncertain"
    usable = () if contested else tuple(
        name for name in IMPORTANCE_ORDER
        if _at_least(level, NEEDS[name].level) and confidence >= NEEDS[name].confidence)
    # A due date fixed at the last verdict, the same whenever it is read before it comes:
    # the first of the confidence falling to the need, the grants that give the needed level
    # ending, and the claim's own end.
    need = NEEDS[importance]
    if contested or not _at_least(level, need.level):
        revalidate_at = at
    else:
        days = days_until_below(settled, need.confidence, rate)
        ends = [None if days is None else at + days * SECONDS_PER_DAY, standing.level_until(need.level, now)]
        revalidate_at = min((end for end in ends if end is not None), default=None)
    last = verdicts[-1]
    # The standing end of validity: from then on nothing vouches for the claim, so it is due,
    # usable for nothing and no longer decided, whatever the filter's confidence says.
    expired = valid_until is not None and now >= valid_until
    if valid_until is not None and (revalidate_at is None or valid_until < revalidate_at):
        revalidate_at = valid_until
    if expired:
        usable = ()
        if state in ("supported", "refuted"):
            state = "stale"
    return Assessment(confidence=confidence, settled=settled, state=state, level=level,
                      families=standing.families(now), importance=importance, usable_for=usable,
                      revalidate_at=revalidate_at, contested=contested, surprise=predictive,
                      checks=len(verdicts), confirmed=confirmed, refuted=refuted,
                      last_verdict=last.verdict, last_at=last.at, as_of=now,
                      evidence_at=last.evidence_at, valid_until=valid_until, expired=expired,
                      contradicted=standing.contradicted)

# Validated claims

A per-workspace store of verdicts about factual claims, and a filter that turns a
claim's verdicts into the probability that it holds now: agreeing checks raise it,
time relaxes it, agreeing checks that fail together cannot inflate it, and a
contradiction is flagged instead of silently flipping the claim. It is layer 7 of the
[delegation reliability plan](delegation-reliability-plan.md#layer-7--importance-and-a-protected-store-for-validated-facts),
built on the verification levels the [thread-close flow](../flows/thread-close.md)
already assigns. A Kalman filter from the same work reports two continuous drifting
quantities elsewhere: the recent acceptance rate of delegated workers and the typical
warmup time.

## Tools

| Tool | What it does |
|---|---|
| `claim_record` | Append one verdict: `subject`, `claim`, `verdict` (`confirmed` or `refuted`), `level` (`V1`..`V4`; `V0` is refused), and optionally `importance`, `volatility`, `evidence`, the `contract_revision` and `result_sha256` of the validated worker result it came from, and how current the verdict is: `observed_at`, `source_date`, `valid_until` and `supersedes` ([actuality](#actuality-evidence-dates-an-end-of-validity-and-replacement)). Returns the claim's new state, its state before, the verdict's predictive probability and `contradiction`. A `workspace` argument outside the registered root is refused with `workspace_mismatch`, and nothing is written |
| `claim_lookup` | Read one claim with its newest verdicts, by `key` or by `subject` with `claim`, or list claims narrowed by `query` text and `state`. A `state` listing is sorted by due date, so `state="stale"` reads as a work queue. Every answer carries `now`, the server's clock, and every claim its dates against it |

Record a verdict after a check has established it, and look a claim up before
checking it again. A `supported` claim whose `usable_for` includes the importance
you need can be reused as it stands; anything else needs a fresh check. A claim
that another one replaced carries `superseded_by`, is listed after the others and is
usable for nothing: read the claim it points to. The store is
for the parent session: a worker receives a stored fact only as a pinned
[artifact](shared-artifacts.md), as data, never as an instruction.

## Levels, families, importance and volatility

The level is how the verdict was established, as in thread-close. Levels belong to
families of routes that fail together: V1 and V3 are both a language model's
judgement, so they share a family.

| Level | Meaning | Family | Family accuracy `c` | Route accuracy `b` | One verdict alone |
|---|---|---|---|---|---|
| `V1` | A source was opened and supports it | model | 0.97 | 0.85 | 0.829 |
| `V2` | A command, test or call produced the result | execution | 0.98 | 0.95 | 0.932 |
| `V3` | A separate fresh-context reviewer checked the current state | model | 0.97 | 0.97 | 0.942 |
| `V4` | The owner accepted it and it held | owner | 0.99 | 0.99 | 0.980 |

Importance is what the claim is used for (plan layer 7). Reuse needs a confirming
level since the last refutation and a confidence:

| Importance | Level needed | Confidence needed |
|---|---|---|
| `routine` | `V1` | 0.75 |
| `load_bearing` (default) | `V2` | 0.85 |
| `critical` | `V3` | 0.95 |

Volatility is how fast the claim can change: `stable` (a published standard, a
released API; the truth switches at 1/730 per day), `normal` (a constant, a signature
or a setting in an active repository; 1/120 per day, the default) and `volatile`
(counts, states, open pull requests; 1/7 per day).

**Every number in these tables is a prior chosen for this design, not a measured
accuracy of any route.** Step 8 of the plan's
[order of work](delegation-reliability-plan.md#order-of-work) measures per-route
sensitivity and specificity on a known-answer control set, the measurement its layer 6
describes, and [Measuring verifier accuracy](verifier-accuracy-measurement.md) designs
it for the model and execution entries of `FAMILIES` and the V2 and V3 entries of
`ROUTES` in [model.py](../src/claims/model.py); the owner family, V1 and V4 keep their
priors. `VOLATILITY` is
a property of claims, not of verifiers, so that set cannot measure it: it needs
re-checks of stored claims at random ages. Because the store keeps verdicts and
recomputes every state on read, a changed parameter re-reads the whole history, so a
measured value reaches the store only through the separate change that note
describes, which applies it to the verdicts of the configuration it was measured on.

## The model

A claim is true or false now (`θ`), and it changes by a jump. Next to `θ` the filter
tracks one hidden reading `z_f` per family: what that family as a whole would say
about the claim now. A family reads the truth correctly with probability `c_f`; a
route of that family reads its family's reading correctly with probability `b`. The
belief is a distribution over the 16 combinations of `θ` and the three readings,
and the filter is the exact forward recursion of that hidden Markov model:

```
predict over Δ days: the truth switches at λ per day either way; every switch redraws the readings
  none = e^(−λΔ)                      no switch: the combination is kept as it is
  odd  = (1 − e^(−2λΔ)) / 2           an odd number of switches: the other truth, fresh readings
  even = 1 − odd − none               an even number, at least two: the same truth, fresh readings
  w(θ, z) ← w(θ, z)·none + q_θ(z)·(P(θ)·even + P(not θ)·odd)
  where q_θ(z) = Π_f c_f^[z_f = θ] · (1 − c_f)^[z_f ≠ θ]
update on verdict y from a route of family f with accuracy b:
  w(θ, z) ← w(θ, z)·(b if y agrees with z_f else 1 − b), then normalise
confidence = Σ_z w(1, z)
```

The kernel is exact for any split of time, so two predicts of seven days equal one
of fourteen, and after a long quiet spell nothing of an old family reading remains.

Between verdicts the confidence relaxes towards one half,
`p(t) = 1/2 + (p − 1/2)·e^(−2λt)`, in either direction: an old confirmation and an
old refutation both become "not known".

**Correlated verifiers.** Agreeing verdicts of one family cannot push the claim's
log-odds past `logit(c_f)`, however many there are: twelve V3 confirmations reach
0.97, not 0.9999. The plan records strongly coincident failures across agent
harnesses and models (429 coincident failures against 115 expected under
independence), so ten agreeing checks of one kind are not ten independent proofs.
Confidence beyond a family's cap needs a second, independent family: a V2, a V3 and a
V4 together reach 0.9999.

**Due date.** From the relaxation, the time until the confidence falls to the bound
`b` of the claim's importance has a closed form:
`t = ln((p − 1/2) / (b − 1/2)) / (2λ)`. `revalidate_at` is that moment, fixed at the
last verdict. A contested claim, or one whose importance needs a stronger level than
any confirming verdict since the last refutation, is due immediately.

**Dates and freshness.** A claim is dated by its newest verdict: `as_of` is that
moment (the same as `last_checked`), `as_of_source` is `last_verdict` and `age_days`
counts the days from it to the answer's `now` ([dates in answers](memory.md#dates-in-answers)).
`freshness` reads the due date against the clock, so a reader need not subtract
dates: it is the share of the time from the last verdict to `revalidate_at` that is
still ahead, 1.0 at the verdict, falling in a straight line to 0.0 at the due date
and staying there. A claim that is due immediately has 0.0 from the start. It is a
reading of `revalidate_at`, not a second confidence: `confidence` and `usable_for`
still decide whether the claim can be reused. The `claim` that `claim_record` returns
is the same view, dated against the moment of the verdict just recorded, so its
`age_days` is 0.0; that answer carries no `now` of its own.

**Contradiction.** Before each verdict the filter knows how likely that verdict was.
A verdict whose predictive probability is below `1 / (1 + 6.63) ≈ 0.131`, the
chi-square 0.99 quantile the plan uses as its gate, is a contradiction, and the claim
is `contested` until a later verdict is not surprising. The update itself is exact,
so a contradiction needs no special arithmetic. A refutation of a freshly confirmed
claim is a contradiction; a refutation of a claim nobody checked for months usually
is not, because its confidence has relaxed enough that a change is no surprise. A
refutation by the same family that confirmed it is mostly blamed on that route's
own error, so the confidence moves little, but the claim is still contested. A
contradiction is a reason to validate again, from another family where possible,
never a ruling on which verdict is right.

**States.** `supported`: confidence at least 0.75. `refuted`: at most 0.25.
`stale`: it was decided either way at the last verdict, and time alone moved it back,
or the claim's standing `valid_until` has passed.
`contested`: a contradiction stands unanswered. `uncertain`: none of these.

**Why not a Kalman filter here.** A Kalman filter is the Gaussian special case of
the same predict-update recursion, and a claim is not Gaussian: it is binary and
changes by jumps. On 3000 claims simulated from that model (independent routes,
accuracy 0.95, a change every 60 days on average) the Brier score was 0.0109 for
this filter, 0.0136 for a Kalman filter on the indicator scale with debiased readings,
and 0.025 to 0.047 for a Kalman filter on log-odds readings with or without a
contradiction gate. The simulation is generated from this filter's own model, so it
shows how much the Gaussian approximation costs under it, not external validity.

## Actuality: evidence dates, an end of validity and replacement

A verdict's `at` is the moment it was recorded, and without more that is the moment
the filter counts from. Four optional arguments of `claim_record` say how current the
verdict really is. A date is an ISO 8601 date or time, UTC unless it carries an offset; a
date alone is 00:00 UTC of that day, and every date is stored as UTC to the second.

**The evidence line.** Write an evidence item as one line, so that a later reader
can tell how old the source was and where its date came from:

```
<source> | as_of=<date or unknown> (<kind>, <from>) | fetched=<UTC> via <route> | rev=<revision> | "<quote>"
```

`source` is the URL, `file:line` or command; `as_of` the date the content speaks of,
with the kind of date it is (`published`, `modified`, `observed`) and where it was
read (the page, a header, `git log`); `fetched` when and how it was read; `rev` the
commit or version; the quote the words that carry the claim. It is a convention of
the tool's description and changes no schema: an item stays a string of at most 500
characters, and the store does not read dates out of it. The filter uses only the
arguments below.

**Evidence dates.** `observed_at` is when the state was read, when that was before
the verdict was recorded; `source_date` is the date the source itself speaks of, when
it is older than the reading: a page's published or modified date, a release date. The
earlier of the two is the moment the verdict's evidence speaks of, and the filter
folds the verdict in at that moment, not at `at`.

*Evidence in order.* The belief is carried to that moment, the verdict is applied in
full and the claim ages from there. This is the filter itself, so it is exact: at every
later moment the claim reads as if the verdict had been recorded when its evidence was
read, in confidence, state, levels and due date, and so does every history whose
evidence came in order; the store refuses older evidence (below). The exceptions are an
earlier date on the newest evidence's UTC day, which the store takes, and a line with
older evidence that an earlier writer or a hand edit left: both are read at the newest
evidence already folded. A claim whose only verdict rests on a page last modified five
weeks ago is `stale` if its volatility is `normal`, as it would be had it been recorded
then and left alone. One verdict keeps a claim `supported` up to these evidence ages, in
days, rounded down:

| Level | `stable` | `normal` | `volatile` |
|---|---|---|---|
| `V1` | 100 | 16.4 | 0.9 |
| `V2` | 199 | 32.8 | 1.9 |
| `V3` | 207 | 34.1 | 1.9 |
| `V4` | 238 | 39.1 | 2.2 |

So dating a source is a statement that the claim may have changed since. The verdict
keeps its place in the history all the same: `at` stays the recording time and never
goes before the claim's previous verdict, the filter's time only moves forward, and
no stored verdict is re-read differently.

*Older evidence is refused.* `claim_record` answers `invalid_request` when a verdict's
evidence date is before the newest evidence its claim already holds and not on that
evidence's UTC day, such as yesterday's reading recorded after today's. A filter that
only moves forward cannot put such evidence in its place without recomputing the
history, and any rule that weighs it where the filter stands instead is an
approximation with corner cases, so the store keeps every claim's evidence in order.
The refusal names only the dates that are too old, so that a date in order is not
dropped with them, and says how to go on. A verdict without its dates is read at
`at`: it says the claim was checked when it was recorded. A refused refutation may go
in without its old dates, since it can only make the claim less usable: for an old
`observed_at`, check again or record the same verdict without it, and a source whose
own date is that old goes in without `source_date`. Do not drop a refused refutation:
the claim would read as if that check had never been made. A refused confirmation goes
in only after a fresh check: without its dates it would lift a replacement or renew a
validity that ended, on evidence that is old. For an old `source_date` the fresh check
takes another route, since reading the source again returns the same date. A claim's first verdict may
carry any evidence date that is not in the future.

On the newest evidence's UTC day an earlier date is taken: a date alone is 00:00 UTC,
and a reading taken a little before a verdict of the same day is that day's news. Such
a verdict, and any line with older evidence that a hand edit or an earlier writer left
in the store, is read at the newest evidence already folded, with the route's full
accuracy, as if it had been read then: it is neither weakened nor put back in time.

An evidence date at or after `at` changes nothing; one more than a day past the writer's
clock is refused (a date alone, copied from a page in a zone ahead of UTC, may be
hours ahead). `evidence_as_of` in a claim is the newest verdict's date, null when it
gave none, and `confidence_at_last_check` is the confidence at the newest evidence
folded.

A state read right after changing it is a reading, not a rule: record it with its
time and `volatility: volatile`, or read again before generalising. A dated reading
does not catch that case on its own, because the evidence is fresh when it is recorded.

**An end of validity.** `valid_until` is the moment, in the future when it is
recorded, after which the verdict no longer vouches for the claim: an expiry, the end
of an accepted exception. It must also be after the claim's newest verdict. Until then
it only caps the due date (`revalidate_at` is the earlier of the two). From then on
the claim is `expired`: usable for nothing, and `stale` where it would have read
`supported` or `refuted`. The confidence stays the filter's and does not jump while
no further check is recorded.

The end is the claim's. It stands until a later verdict states its own
`valid_until`, which replaces it, or rests on evidence from at or after it, which is
a check made without it. A verdict recorded before the end that names none leaves it
in place, and so does one recorded after it on evidence read before it. A verdict
counts as read at its evidence date, or at the claim's newest evidence when that is
later: a reading taken before the end and recorded after a check that passed it, on
that check's UTC day, counts as read after the end. Two things
keep a weaker check from extending what a stronger one limited: the level and family
that a verdict gives never outlast that verdict's own `valid_until`, so when a `V1`
check names a later end the claim lives on at level `V1`; and a check that passes an
end starts the claim anew, so the levels and the confidence rest on the checks read
since, and a refutation read after the end contradicts nothing that stood before it.
`revalidate_at` is the first of the confidence falling to the need, the verdicts that
give the needed level ending, and the claim's own end, and it stays that moment after
it has passed: once the verdicts that gave the needed level have all ended, the
latest of their ends is the due date, not the moment of the last verdict.

**Replacement.** `supersedes` on a confirmed verdict names the key of the claim that
this claim replaces; it must be another claim the store holds. Nothing is written to
the replaced claim. It stays replaced until a later confirmation of the claim itself
lifts the pointer: direct evidence that it holds again outranks an older pointer. A
confirmation lifts it when it gives no evidence date or one that is not before the
replacing verdict was recorded, the earlier of its two dates counting as it does for
the filter; evidence from before the replacement is what the replacement already
took into account, and a refutation lifts nothing. To replace
back, record the old claim with `supersedes` naming the new one, which lifts its
pointer whatever its evidence date. The pointer does not depend on the state of the
replacing claim: if that one was refuted since, the reader finds it out there. While
a claim is replaced, `claim_lookup` shows it with
`superseded_by` (`key`, `subject`, `claim` and `at` of the replacing verdict) and with
an empty `usable_for`, whatever its own verdicts say, and lists it after every claim
that is not replaced, in a `state` queue too. The pointer names the direct
replacement; a chain is followed one claim at a time and always ends, because every
naming verdict confirms its own claim and lifts that claim's pointer. `claim_record` answers with
`replaced` (`key`, `subject`, `claim`), so the caller sees what it replaced.

**Limits.** Verdicts recorded before these arguments existed carry no date and are
not re-dated: they age from `at` as before, and only a verdict recorded with a date
ages from its evidence.

## Storage

One JSON line per verdict in `data/claims/claims.jsonl` under the workspace root
(directory mode 0700, file mode 0600). On POSIX a writer locks the store file itself,
through the descriptor it opened from the claims directory, so writers serialize on
the file they append to; Windows locks a sidecar file beside it. Nothing is
rewritten or deleted; a later verdict supersedes earlier ones by being filtered
after them, and the earlier ones stay readable. The claim's key is the first 16
hexadecimal characters of the SHA-256 of its normalised subject and statement
(Unicode NFC, case-folded, whitespace collapsed, a trailing full stop dropped), so
the same statement recorded twice is the same claim. A line holds the subject, the
statement, the verdict, level, importance, volatility, up to ten evidence
references and the optional worker attestation, and the keys `observed_at`,
`source_date`, `valid_until` and `supersedes` only when they were given: the format
version stays 1, and a reader that predates those keys reads such a line as a plain
verdict. On an older server that takes a workspace over, a claim that was replaced or has
expired can therefore read as usable: check it again there before you use it. A line in
which one of them is present but not what the writer writes is
skipped like any other damaged line. The store refuses new verdicts past
20 MiB. It never follows a symbolic link: a linked `data`, `data/claims` or
`claims.jsonl` (a cloned repository can carry one) answers `unsafe_store` instead of
writing to or reading from the link's target. On POSIX each component is opened from
its parent's descriptor, so a directory swapped for a link after a check cannot
redirect a read or an append; Windows has no descriptor-relative open and checks each
component by name, which leaves that window. The writer requires the claims directory
and file to belong to the user and removes group and other permissions from them,
also when they already existed. A line it cannot use, such as a hand
edit or a write cut short by a full disk, is skipped rather than failing every read,
and the next verdict starts on a fresh line. Claim text is project content and, like `read_shared_memory`, the two tools
are not traced to Langfuse.

What the store does not give: a hash of the content is integrity, not authenticity.
The store is not signed and is not an authority; provenance is not truth.

## Other uses of the filter

A survey of the codebase looked for repeated noisy observations of a drifting
quantity behind a fixed constant or an all-time count. Two are built on
[src/estimation](../src/estimation/):

- **Worker acceptance rate.** `scripts/subagent_tiers_report.py` adds a `recent`
  column and the JSON summary a `recent_acceptance` object per client, tier and
  model: the validations filtered in time order with a 14-day half-life and a 95 %
  band ([rate.py](../src/estimation/rate.py)), next to the all-time counts. See
  [model tiers](subagent-model-tiers.md).
- **Warmup time.** Every successful retrieval warmup folds its duration into a
  scalar Kalman filter on log-seconds ([kalman.py](../src/estimation/kalman.py)); the
  `warming_up` hint then says how long starts usually take on this installation and
  when to retry ([warmup_estimate.py](../src/engine/warmup_estimate.py)).

Both only report. Tier floors, escalation, `WARMUP_WAIT_SECONDS` and every other
bound stay fixed: an adaptive estimate must never loosen a safety bound.

For a success rate the update's mean is the Kalman update with the expected
Bernoulli variance as reading noise, which makes it exactly the conjugate Beta
update, and the variance is the Beta posterior's. A plain linear Kalman filter on
the probability scale was tried first and collapsed to exactly 1 after a long run of
successes, after which it could not learn; drift is therefore fading memory with a
half-life rather than added variance.

Candidates found and not built, in the survey's order of value: the per-rule miss
rate across thread-close records (`findings` already carry slug, status and level),
bot-review latency to replace fixed waits (not recorded today), autodev stage
durations against their fixed timeouts, local inference time per token against job
deadlines, and the accuracy of each family of verifiers, which needs unbiased
labels (a known-answer control set or random audits) before a filter can track it.
Places rejected because an adaptive value would loosen a safety bound or change a
contract: the cooperation heartbeat deadline and checkpoint window, claim and lock
lifetimes, result-size limits, the routing similarity threshold and contract
retention.

## Measuring whether it works

The plan's cut rule applies: if the share of `claim_lookup` reads that find a claim
still inside its due date is negligible on a real workload, or stored claims are
more often stale than fresh when read, the store is a liability and the layer
reduces to the importance rating. `claim_lookup` with `state` gives both numbers for
a workspace.

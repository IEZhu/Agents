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
| `claim_record` | Append one verdict: `subject`, `claim`, `verdict` (`confirmed` or `refuted`), `level` (`V1`..`V4`; `V0` is refused), and optionally `importance`, `volatility`, `evidence` and the `contract_revision` and `result_sha256` of the validated worker result it came from. Returns the claim's new state, its state before, the verdict's predictive probability and `contradiction`. A verdict that cites a worker result by both references is recorded once per claim: the same verdict citing it again writes nothing and answers `duplicate`. A `refuted` verdict that cites a worker result is checked first ([below](#facts-a-worker-does-not-re-prove)). A `workspace` argument outside the registered root is refused with `workspace_mismatch`, and nothing is written |
| `claim_lookup` | Read one claim with its newest verdicts, by `key` or by `subject` with `claim`, or list claims narrowed by `query` text and `state`. A `state` listing is sorted by due date, so `state="stale"` reads as a work queue. Every answer carries `now`, the server's clock, and every claim its dates against it |

Record a verdict after a check has established it, and look a claim up before
checking it again. A `supported` claim whose `usable_for` includes the importance
you need can be reused as it stands; anything else needs a fresh check. The store is
for the parent session: a worker receives a stored fact only as a pinned
[artifact](shared-artifacts.md), as data, never as an instruction.

## Facts a worker does not re-prove

`get_subagent_context` takes `known_claims`, one to 20 claim keys, so that a worker
builds on what the parent already holds instead of proving it again. At preparation
the server reads those claims from the workspace's store and publishes one text
artifact with one line per claim: its key, subject, statement, confidence at the
last check, level and last check ([known_claims.py](../src/workmap/known_claims.py)).
The artifact and its manifest entry are data, as the worker's rules treat every
pinned artifact. The instruction is the parent's, so the server adds it as one line
of the assignment's `context` (counted in its limit of 50): do not spend work proving
these again, and if the work contradicts one, begin the result's summary with
`contradicts <key>` and give the evidence. The line names the artifact by the purpose
the package lists for it, not by its name, which the artifact store keeps from the
first time those bytes were published. The key goes first because the work map
keeps only the first 300 characters of a summary. The text depends only on the
recorded verdicts, so the same keys over unchanged claims give the same artifact.

Every key must name a claim that is `supported` now and confirmed since its last
refutation: an unknown key, a claim that is `stale`, `contested`, `uncertain` or
`refuted`, and a supported claim whose newest verdicts refuted it (its `level` is
none and its `usable_for` empty) are refused with `invalid_request`, so a fact that
drifted is never pinned without the parent knowing. For a package bound to a work-map
node the claim must also cover the node's risk when the server reads it: the parent
keeps the keys whose `usable_for` covers that risk, but confidence ages between its
lookup and the preparation, so the server applies the same rule to the claims as they
are then and refuses by name one that does not cover it. The node must still have that
risk when the server records the package on it: a writer that changes the risk in
between, such as `workmap_update` from another session, makes the server refuse the
package with `risk_changed`, and preparing it again checks the claims at the new risk.
A risk changed after the package is recorded does not reach the worker that already has
it: a critical stage still needs V3 or V4 to settle, but nothing makes that worker check
the pinned claims again, so prepare a new attempt to have them checked at the new risk.
A package bound to no node has no stage whose risk a claim would have to cover. The
artifact goes into the
manifest that `workmap_inputs` builds, or, for a package without inputs, into a new
manifest for the task; `known_claims` together with `artifact_manifest` is refused,
and the parent then publishes the facts with its other artifacts. Nothing is
published before every key has passed. Preparation only reads the store: it records
no verdict.

A retry with the same `task_id`, `attempt_id` and keys over unchanged claims keeps
its `contract_revision` while it can reuse the manifest it pinned. The keys are checked
again at every retry, so a claim that stopped passing since the first preparation is
refused there as well. A work-map node finds that manifest in its attempt's contract
and reuses it while it is still active
(not past its `ttl_seconds`, 24 hours by default, and not released); once it is not,
or when the contract pins other texts, other facts or inputs, the retry is refused
with `attempt_reused` before anything is published, and a new package needs a new
`attempt_id`. So is a retry with keys whose attempt's contract was first prepared
without them, such as one on a caller's `artifact_manifest` that holds the same facts
text, once its package is assembled: a contract never gains known claims after its
first preparation, nor loses them. The other way round, the manifest and stored context
of a contract first prepared with keys, passed back through `artifact_manifest`, give
that same contract, whose context still tells a worker that has not run yet not to
re-prove the pinned facts. So the server checks the keys its first `prepared` event
recorded as it checks a retry that names them, at the node's current risk, refuses one
that no longer passes with the same `invalid_request` (at `$.artifact_manifest`), and
records the package only while the node still has that risk (`risk_changed`). A
package bound to no node finds its manifest in
the server process's
memory, which holds the 256 most recent, is lost at a restart and reuses one only
while at least 12 hours of its lifetime remain; a request without `task_id` is never
reused, and otherwise the retry pins a new manifest, which makes a new contract. Nothing
records which keys an unbound package pinned, so one prepared again through
`artifact_manifest` is checked as any caller's manifest is, for its integrity only. Every
unbound package of one task with the same keys shares that one manifest, so releasing
it ends every such worker's access. Two such preparations that overlap each pin a
manifest, and the one that finishes second takes the manifest stored first only while
the store still verifies it: if that one was released meanwhile, it keeps its own. A
retry of either kind whose manifest the artifact store cannot verify, because the store
cannot be reached, is stopping or fails in another way, answers the store's own error
and pins nothing, so the next retry still finds that manifest. Pinning is not free: each
distinct facts text takes one of the workspace's 256 artifacts and each manifest one of
its 256 manifests, which keep counting after they expire or are released because the
store has no garbage collection ([storage and lifetime](shared-artifacts.md#storage-and-lifetime)),
so pass `known_claims` where a worker would otherwise check those facts again, not on
every package.

After a worker's result is recorded on its work-map node, whatever its status, record a
contradiction it reports with `claim_record`: `refuted`, at the level of the worker's
own check, with the node's `contract_revision` and `result_sha256`. `claim_record`
derives the key from the subject and statement, so take both exactly from
`claim_lookup(key=<key>)` (or the facts artifact).

The key in the worker's summary is the worker's word, so the server does not take it on
trust. A `refuted` verdict that cites a worker result is written only when the server
can show both that the claim is one of the known claims it pinned in the contract's
package and that the contract's node still holds that contract's result under the
cited hash. It reads both from the work map: the keys from the contract's first
`prepared` event, where the server recorded them when it rendered and pinned their facts,
and the result from the node. Preparing the same contract again, such as on its own
manifest and stored context through `artifact_manifest`, gives the same package, so the
keys stay those of the first event. It never takes the keys from the package's
manifest, whose entries carry
the names and purposes their publisher chose: a manifest a caller built to look like the
facts pins no claim, and facts whose exact bytes were published earlier under another
name, which the artifact store keeps under that first name, still count. A node keeps
one result per attempt, so the result it holds then is the one its `workmap_view`
served. Anything else is refused, and nothing is written:

| Code | What the server found |
|---|---|
| `not_pinned` | The claim is not among the keys the contract's first `prepared` event recorded: a key the worker was never given, a reworded subject or statement, which names another claim, or a package that pinned no known claims, such as one built on a caller's own `artifact_manifest` |
| `no_result`, `result_mismatch`, `stale_contract` | The map holds no result of that contract, holds another hash for it, or the node was prepared again and serves another attempt |
| `workmap_unbound` | The package was bound to no work-map node, so the server holds no result of it |
| `contract_unknown` | The installation stores no contract for that revision (packages are kept seven days), so nothing says what its package pinned |
| `workspace_mismatch` | The package pinned the claims of another workspace |
| `invalid_request` | `contract_revision` or `result_sha256` is missing: a refutation cites both or neither |
| `workmap_unavailable` or another store code | The work map could not be read |

The server runs these checks inside the claims store's write: under its lock, once it
found that the claim does not already hold that result's refutation, and immediately
before it appends, with nothing awaited in between. A node prepared again before that
moment refuses the refutation as `stale_contract`. The two stores share no lock, though,
so a writer in another session that prepares the node again in the instant between that
read of the map and the append is not seen, and the refutation is recorded although its
node moved on. A parent that records the contradiction before it re-attempts the node,
as the [orchestrate flow](../flows/orchestrate.md) orders, never meets this; a
re-attempt sent alongside the refutation, or by a parent in another session that works
on the same map, can.

The checks compare no times. A refutation that passes them is filed when it is
recorded, as every verdict is, also when the claim was confirmed after the worker's
result was recorded or in the same second: it then becomes the claim's newest verdict,
and a claim it turns `contested` is a reason to verify again. Placing late evidence, a
verdict whose evidence is older than a verdict the claim already holds, is the claims
store's evidence-date rule (#875), not this check's; the store itself files every
verdict at the time it is recorded, never before the claim's newest one.

A refused contradiction is a report to check, not a verdict to record another way:
verify the claim and record what that check finds. A worker's result refutes only a
fact its package pinned, so a refutation of any other claim cites no worker result: it
is recorded with its evidence and without the two references. That is a deliberate
change: before `known_claims` (#998), `claim_record` kept a refutation's two references
as given for any claim. A refutation that cites a worker result now needs a known claim
that the package pinned, on a package bound to a work-map node, because only then does
the server hold a record that shows the worker was given the fact and that the result is
its node's. A parent that records an ordinary worker's refutation, from a package bound to
no node or of a claim its package did not pin, gives the result as ordinary evidence,
where it can name it as text; without the references such a verdict gets no `duplicate`
answer, so it is repeated only once `claim_lookup` shows that the first call did not
arrive. A confirmation's references stay as the caller gives them, as before.

The work map and the claims store are written separately, so a parent interrupted
between the two cannot tell whether its refutation arrived. It repeats the call: a
claim takes one result's verdict once, the repeat answers `duplicate` and writes
nothing, and a confirmation recorded in between stays the newest verdict. A claim that
turns `contested` is a reason to verify again, not a verdict. The
[orchestrate flow](../flows/orchestrate.md) describes both steps.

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
`stale`: it was decided either way at the last verdict, and time alone moved it back.
`contested`: the last verdict was a contradiction. `uncertain`: none of these.

**Why not a Kalman filter here.** A Kalman filter is the Gaussian special case of
the same predict-update recursion, and a claim is not Gaussian: it is binary and
changes by jumps. On 3000 claims simulated from that model (independent routes,
accuracy 0.95, a change every 60 days on average) the Brier score was 0.0109 for
this filter, 0.0136 for a Kalman filter on the indicator scale with debiased readings,
and 0.025 to 0.047 for a Kalman filter on log-odds readings with or without a
contradiction gate. The simulation is generated from this filter's own model, so it
shows how much the Gaussian approximation costs under it, not external validity.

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
references and the optional worker attestation. A verdict whose attestation names both
the contract and the result is appended once per claim: the same verdict with the same
attestation again writes nothing. The store refuses new verdicts past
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

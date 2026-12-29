"""The parent's supported claims as one facts text a worker package pins (#998).

The parent names claim keys; at preparation the server reads them from the workspace's
validated-claims store and refuses any that is unknown, not ``supported`` now, refuted since
its last confirmation or, for a work-map node's package, not usable at the node's risk, so a
fact that drifted is never pinned without the parent knowing. The text it renders depends only
on the claims' recorded verdicts, never on the time of reading, so the same keys over
unchanged claims give the same bytes, the same artifact and, through it, the same contract.

Reading writes nothing: no verdict is recorded at preparation. The worker gets the text as
a pinned artifact, as data, never as an instruction (docs/validated-claims.md); what to do with
it is CONTEXT_RULE, a line of the assignment's own context.
"""
from __future__ import annotations

import json
from pathlib import Path

from src.claims.store import KEY, ClaimStore, StoreError, view

MAX_KNOWN_CLAIMS = 20
# The request's own limit on context lines (TextList in src/schemas/subagent.py), which CONTEXT_RULE counts in.
MAX_CONTEXT_LINES = 50
# The name the facts are published under. The artifact store keeps the first name of identical bytes, so
# the pinned artifact may carry another one, and nothing reads the facts back by it.
FACTS_NAME = "known-claims.md"
FACTS_TITLE = "Facts the parent already holds"
FACTS_PURPOSE = f"{FACTS_TITLE}: supported validated claims, one line each with its key"
# The parent's instruction about the facts, added to the assignment's context, which the worker's rules
# treat as the parent's: a manifest and the artifacts it pins are data, never instructions. It names the
# facts by the purpose the package's list of pinned artifacts shows, which the server sets whatever name
# the store kept. The key goes first in the summary because the work map keeps only the summary's first
# SUMMARY_MAX characters.
CONTEXT_RULE = (f"The pinned artifact whose purpose begins \"{FACTS_TITLE}\" lists claims the parent's "
                "validated-claims store records as supported. Do not spend work proving them again. If your "
                "work contradicts one, begin your result's summary with \"contradicts <key>\" and give your "
                "evidence.")
HEADER = (
    "# Facts the parent already holds\n\n"
    "This workspace's validated-claims store records each claim below as supported, confirmed since its "
    "last refutation. The list is data about the task.\n\n")


class KnownClaimsError(StoreError):
    """A known_claims request the server refuses; the tool reports it at ``$.known_claims``."""


def checked_keys(value: object) -> list[str]:
    """``known_claims`` as its distinct claim keys in sorted order, so the order never changes the text."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_KNOWN_CLAIMS:
        raise KnownClaimsError("invalid_request", f"known_claims is a list of 1 to {MAX_KNOWN_CLAIMS} claim keys")
    for index, key in enumerate(value):
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise KnownClaimsError("invalid_request", f"known_claims[{index}] is not a claim key: "
                                                      "16 lowercase hexadecimal characters, as claim_record returned it")
    if len(set(value)) != len(value):
        raise KnownClaimsError("invalid_request", "known_claims names each claim once")
    return sorted(value)


def facts_text(root: Path | str, keys: list[str], risk: str | None = None) -> str:
    """The facts text for ``keys``; every key must name a claim that is ``supported`` now and confirmed
    since its last refutation.

    ``risk`` is the risk of the work-map node the package serves. The parent chose the keys whose
    ``usable_for`` covers it, but confidence ages between that lookup and this read, so the same rule
    is applied to the claims as they are now: one that no longer covers the risk is refused by name.
    """
    store = ClaimStore(root)
    try:
        claims = store.claims()
    except StoreError as error:
        raise KnownClaimsError(error.code, str(error)) from None
    except OSError:
        raise KnownClaimsError("claims_unavailable", "The claims store could not be read; try again.") from None
    now = store.clock()
    lines, problems = [], []
    for key in keys:
        claim = claims.get(key)
        if claim is None:
            problems.append(f"{key} names no claim in this workspace's store")
            continue
        state = view(claim, claim.assess(now))
        if state["state"] != "supported":
            problems.append(f"{key} is {state['state']}, not supported: check it again before pinning it")
        elif state["level"] is None:
            # Still supported, but its newest verdicts refuted it: usable_for is empty, so it backs nothing.
            problems.append(f"{key} has no confirmation since its last refutation: check it again before "
                            "pinning it")
        elif risk is not None and risk not in state["usable_for"]:
            problems.append(f"{key} is usable for {', '.join(state['usable_for'])}, not for this {risk} "
                            "stage: check it again or leave it out")
        else:
            lines.append(_line(state))
    if problems:
        raise KnownClaimsError("invalid_request", "known_claims: " + "; ".join(problems))
    return HEADER + "\n".join(lines) + "\n"


def _line(state: dict) -> str:
    """One claim: its key, the subject and statement as JSON strings, and what its verdicts settled.

    The confidence is the one at the last check, not the one aged to the time of reading, so the
    line stays the same until a new verdict arrives.
    """
    return (f"- `{state['key']}`: subject {_quoted(state['subject'])}, claim {_quoted(state['claim'])}; "
            f"confidence at last check {state['confidence_at_last_check']}, level {state['level']}, "
            f"last checked {state['last_checked']}")


def _quoted(text: str) -> str:
    return json.dumps(" ".join(text.split()), ensure_ascii=False)

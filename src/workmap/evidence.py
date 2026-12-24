"""A fixed sample of a stored result's evidence, which the parent opens itself before accepting (#999).

Validation checks only that each cited evidence id exists; it never opens a source. The parent
spot-checks instead: it reads this sample, opens each reference with its own tools and counts
the items whose source says what the citing text claims. The sample is drawn here, not by the
parent, so it reads no more of the result than the sample and cannot pick the easy items: the
same result always gives the same items. This module only draws; it never judges a source and
stores nothing.

The daemon imports ``src.workmap.view`` and must not load ``src.engine``, so the parser this
module needs keeps it apart from the views.
"""
from __future__ import annotations

import hashlib
import json

from src.engine.subagent_text import PAYLOAD_KEYS, TextFormatError, is_text_result, parse_result
from src.schemas.subagent import RESULT_MODELS, TaskContract
from src.workmap.store import WorkmapError

SAMPLE_SIZE = 10
REFERENCE_MAX = 500  # what the parent opens: long enough for a path with lines or a URL
DESCRIPTION_MAX = 300
CITING_MAX = 400  # one conclusion, finding or check that cites the item
CITING_SHOWN = 3  # citing texts shown per item; the rest are counted
FIX_MARK = " fix: "  # joins a finding's explanation and its fix line in its citing text
NO_EVIDENCE = "the result lists no evidence"
# Step 6 of the orchestrate flow spot-checks these types, and a text whose type it cannot tell (None).
CHECKED_TYPES = ("research", "review", None)
CANNOT_PASS = "; it cannot pass a spot check: send the node to a new attempt or a verifier"


def sample_key(result_sha256: str, evidence_id: str) -> str:
    """The order of the sample: the SHA-256 of ``<result_sha256>:<evidence id>``, ascending."""
    return hashlib.sha256(f"{result_sha256}:{evidence_id}".encode("utf-8")).hexdigest()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:max(limit - 1, 0)] + "…"


def _cut(text: str, limit: int) -> str:
    """Prose to show: whitespace folded, then clipped. A reference is only clipped, since the
    parent opens it as written and a folded space can name another file."""
    return _clip(" ".join(text.split()), limit)


def _finding_text(label: str, explanation: str, recommendation: str) -> str:
    """A finding's citing text within ``CITING_MAX``, its explanation and fix line sharing the room.

    The parser gives a finding the ids its fix line cites as well, so a long explanation must not
    push the fix line out: each part keeps at least half of the room (the explanation's half
    rounded down), and a part that needs less leaves the rest to the other. A label too long to
    leave any room is clipped with the rest.
    """
    label = " ".join(label.split()) + " "  # measured as shown: every label ends with ": "
    explanation, recommendation = " ".join(explanation.split()), " ".join(recommendation.split())
    room = CITING_MAX - len(label) - len(FIX_MARK)
    first = max(room // 2, room - len(recommendation))
    second = room - min(len(explanation), first)
    return _cut(f"{label}{_clip(explanation, first)}{FIX_MARK}{_clip(recommendation, second)}", CITING_MAX)


def _parsed_text(text: str, contract_revision: str) -> tuple[str | None, dict]:
    """A text result's type and its JSON shape as validation read it, without the contract that validated it.

    The contract is not kept for as long as the map: the exchange prunes it. A result's payload
    section names its result type, so each type is tried and only the one that takes that section
    parses. A text without a payload section, which a result with an empty payload may be, parses
    as every type: its type is then None, since a clean review would read as generic. A line the
    parser would skip is refused here, as validation refused it: a sample drawn from what is left
    would miss the items of that line.
    """
    parsed = []
    unknown = None
    for result_type in PAYLOAD_KEYS:
        # parse_result reads only these three fields of the contract.
        expected = TaskContract.model_construct(result_type=result_type, contract_revision=contract_revision,
                                                bundle_revision="")
        try:
            parsed.append((result_type, *parse_result(text, expected)[:2]))
        except TextFormatError as error:
            if error.code != "unknown_section":
                raise
            unknown = error
    if not parsed:
        raise unknown
    result_type, payload, problems = parsed[0]
    if problems:
        raise problems[0]
    return (result_type if len(parsed) == 1 else None), payload


def _parsed_json(text: str) -> tuple[str, dict]:
    """A JSON result's type, named by the one payload key its result holds, and the result itself,
    checked against that type's result model so that a shape it no longer has is a format error."""
    payload = json.loads(text)
    result = payload.get("result") if isinstance(payload, dict) else None
    types = [result_type for result_type, key in PAYLOAD_KEYS.items() if isinstance(result, dict) and key in result]
    if len(types) != 1:
        raise ValueError("a JSON result holds exactly one payload key")
    RESULT_MODELS[types[0]].model_validate(payload)  # a ValidationError is a ValueError
    return types[0], payload


def _citing(payload: dict) -> dict[str, list[str]]:
    """Each evidence id with the texts that cite it: conclusions, findings, then checks, in order."""
    cited: dict[str, list[str]] = {}
    result = payload["result"]
    labelled = [(f"conclusion {number}: {item['claim']}", item["evidence_ids"])
                for number, item in enumerate(result.get("conclusions", []), 1)]
    # A finding's ids include those its fix line cites, so its text carries that line too.
    labelled += [(_finding_text(f"finding {number} ({item['severity']} {item['location']}): ",
                                item["explanation"], item["recommendation"]), item["evidence_ids"])
                 for number, item in enumerate(result.get("findings", []), 1)]
    labelled += [(f"check {number} ({item['status']}): {item['name']}", item["evidence_ids"])
                 for number, item in enumerate(payload["checks"], 1)]
    for text, ids in labelled:
        for evidence_id in dict.fromkeys(ids):
            cited.setdefault(evidence_id, []).append(text)
    return cited


def sample(text: str, result_sha256: str, contract_revision: str) -> dict:
    """Up to ``SAMPLE_SIZE`` evidence items of a stored result, the first by ``sample_key``.

    Each item is {id, reference, description, cited_by, cited_by_total}: ``cited_by`` holds the
    first ``CITING_SHOWN`` texts that cite the item, an empty list when nothing does. The answer
    names the result's type, which the map does not keep, or None for a text without a payload
    section. A result that the parser no longer reads whole is refused with ``unreadable_result``;
    any other error is a defect here, not in the stored text, and is left to the server to log.
    """
    try:
        result_type, payload = (_parsed_text(text, contract_revision) if is_text_result(text)
                                else _parsed_json(text))
        evidence: dict[str, dict] = {}
        for item in payload["evidence"]:
            evidence.setdefault(item["id"], item)  # validation refuses a repeated id; the first would win
        cited = _citing(payload)
    except ValueError as error:  # TextFormatError, a JSON decode error and a ValidationError are ValueErrors
        raise WorkmapError("unreadable_result", "the stored result no longer parses as a worker result "
                                                f"({type(error).__name__}), so it cannot be sampled") from None
    chosen = sorted(evidence, key=lambda evidence_id: sample_key(result_sha256, evidence_id))[:SAMPLE_SIZE]
    items = [{"id": evidence_id, "reference": _clip(evidence[evidence_id]["reference"], REFERENCE_MAX),
              "description": _cut(evidence[evidence_id]["description"], DESCRIPTION_MAX),
              "cited_by": [_cut(citing, CITING_MAX) for citing in cited.get(evidence_id, [])[:CITING_SHOWN]],
              "cited_by_total": len(cited.get(evidence_id, []))}
             for evidence_id in chosen]
    answer = {"result_type": result_type, "result_sha256": result_sha256, "evidence_total": len(evidence),
              "sample": items}
    if not evidence:
        answer["note"] = NO_EVIDENCE + (CANNOT_PASS if result_type in CHECKED_TYPES else "")
    return answer

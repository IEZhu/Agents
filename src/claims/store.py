"""Append-only per-workspace storage of claim verdicts, and the views the tools return.

One JSON line per verdict in ``<workspace>/data/claims/claims.jsonl`` (directory
0700, file 0600), appended while the writer holds an exclusive lock on the file.
Nothing is rewritten or deleted: a new verdict supersedes the earlier ones by being
filtered after them, and the earlier ones stay readable, which is what makes a
contradiction over time visible.

A claim is identified by a key derived from its normalised subject and text, so the
same statement recorded twice lands on the same claim. The filtered state is not
stored; it is recomputed from the verdicts on every read with the current
parameters of ``src.claims.model``, so changing a parameter re-reads the whole
history consistently instead of mixing two calibrations.

A verdict may say how current it is (#875), in keys a version-1 line carries only
when they were given, so a reader that predates them reads the line as before:
``observed_at`` and ``source_date`` date its evidence, ``valid_until`` ends what it
vouches for, and ``supersedes`` names the claim that this one replaces. Evidence dated
before a claim's newest evidence, and not on its UTC day, is refused. The filter reads
exactly every history whose evidence came in order; an earlier date on the newest
evidence's UTC day, which is taken, and an older line that an earlier writer or a hand
edit left are read at the newest evidence already folded.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Callable, Iterable
import unicodedata
import uuid

from src import actuality, safe_store
from src.claims import model
from src.safe_store import StoreError

FORMAT_VERSION = 1
SUBJECT_MAX = 200
CLAIM_MAX = 1_000
EVIDENCE_MAX_ITEMS = 10
EVIDENCE_ITEM_MAX = 500
ID_MAX = 32
# Above this size the store refuses new verdicts rather than growing without bound;
# at a few hundred bytes a verdict that is tens of thousands of them.
MAX_STORE_BYTES = 20 * 1024 * 1024
KEY = re.compile(r"[0-9a-f]{16}")
HEX64 = re.compile(r"[0-9a-f]{64}")
STORE_FILE = "claims.jsonl"
STATES = ("supported", "stale", "contested", "uncertain", "refuted")
# The dates of a verdict's evidence: when the state was read, and the date the source speaks of.
EVIDENCE_DATES = ("observed_at", "source_date")
# Every optional moment of a verdict, stored as UTC to the second with a ``Z``.
MOMENTS = (*EVIDENCE_DATES, "valid_until")
# How far past the writer's clock an evidence date may lie. A date without a time is read as
# 00:00 UTC, so one copied from a page in a zone ahead of UTC is not yet past, and a clock runs fast.
FUTURE_TOLERANCE_SECONDS = 86_400.0
# How much of a refused date an error message repeats.
SHOWN_VALUE_MAX = 80


# The shared store error: the claims tools catch it as ClaimError, and the safe-file
# helpers raise it (unsafe_store, store_full) without knowing which store called them.
ClaimError = StoreError


def normalize(text: str) -> str:
    """Unicode NFC, case-folded, whitespace collapsed, one trailing full stop dropped."""
    folded = " ".join(unicodedata.normalize("NFC", text).casefold().split())
    return folded[:-1].rstrip() if folded.endswith(".") else folded


def claim_key(subject: str, claim: str) -> str:
    digest = hashlib.sha256(f"{normalize(subject)}\n{normalize(claim)}".encode("utf-8")).hexdigest()
    return digest[:16]


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _seconds(value: str) -> float:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(text).timestamp()


def _encodable(name: str, value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ClaimError("invalid_request", f"{name} holds a character UTF-8 cannot encode") from None
    return value


def _text(name: str, value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ClaimError("invalid_request", f"{name} is required text")
    value = _encodable(name, " ".join(value.split()))
    if len(value) > limit:
        raise ClaimError("invalid_request", f"{name} is {len(value)} characters; at most {limit}")
    return value


def _choice(name: str, value: object, allowed: Iterable[str]) -> str:
    allowed = tuple(allowed)
    if value not in allowed:
        raise ClaimError("invalid_request", f"{name} must be one of {', '.join(allowed)}; got {value!r}")
    return value


def _evidence(items: object) -> list[str]:
    if items is None:
        return []
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, list) or len(items) > EVIDENCE_MAX_ITEMS:
        raise ClaimError("invalid_request", f"evidence is a list of at most {EVIDENCE_MAX_ITEMS} strings")
    cleaned = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ClaimError("invalid_request", "every evidence item is nonempty text")
        item = _encodable("evidence", " ".join(item.split()))
        if len(item) > EVIDENCE_ITEM_MAX:
            raise ClaimError("invalid_request", f"an evidence item is at most {EVIDENCE_ITEM_MAX} characters")
        cleaned.append(item)
    return cleaned


def _attestation(contract_revision: object, result_sha256: object) -> dict | None:
    if contract_revision is None and result_sha256 is None:
        return None
    for name, value in (("contract_revision", contract_revision), ("result_sha256", result_sha256)):
        if value is not None and (not isinstance(value, str) or not HEX64.fullmatch(value)):
            raise ClaimError("invalid_request", f"{name} is 64 lowercase hexadecimal characters")
    return {"contract_revision": contract_revision, "result_sha256": result_sha256}


def _moment(name: str, value: object) -> float | None:
    """An optional ISO 8601 date or time as POSIX seconds; without an offset it is UTC."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    shown = repr(value)[:SHOWN_VALUE_MAX]
    try:
        if not isinstance(value, str):
            raise ValueError(value)
        moment = datetime.fromisoformat(value.strip())
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = float(int(moment.timestamp()))  # stored to the second
    except (ValueError, OverflowError):
        raise ClaimError("invalid_request", f"{name} is an ISO 8601 date or time such as 2026-12-07 or "
                                            f"2026-12-07T09:30:00Z; got {shown}") from None
    try:
        _iso(seconds)  # a time this platform cannot format would break every later read
    except (ValueError, OverflowError, OSError):
        raise ClaimError("invalid_request", f"{name} {shown} is outside the dates this platform "
                                            "can store") from None
    return seconds


def _supersedes(value: object, key: str, verdict: str) -> str | None:
    """The key of the claim that a confirmed verdict replaces, or None."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    replaced = value.strip().lower() if isinstance(value, str) else value
    if not isinstance(replaced, str) or not KEY.fullmatch(replaced):
        raise ClaimError("invalid_request", "supersedes is the key of the replaced claim: "
                                            "16 hexadecimal characters, as claim_lookup returns it")
    if replaced == key:
        raise ClaimError("invalid_request", "supersedes names this very claim; a claim cannot replace itself")
    if verdict != "confirmed":
        raise ClaimError("invalid_request", "supersedes goes with a confirmed verdict: "
                                            "a refuted statement replaces nothing")
    return replaced


def _stored_moment(value: object) -> bool:
    """A moment the writer could have written: its exact form, of a time this platform formats."""
    if not isinstance(value, str):
        return False
    try:
        return _iso(_seconds(value)) == value
    except (ValueError, OverflowError, OSError):
        return False


def _stored_text(value: object, limit: int) -> bool:
    """Text the writer could have written: nonblank, within ``limit``, encodable as UTF-8."""
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _well_formed(event: object) -> bool:
    """A line the filter and the views can use; anything else (a hand edit, a torn write) is skipped."""
    if not isinstance(event, dict) or event.get("v") != FORMAT_VERSION or not isinstance(event.get("at"), str):
        return False
    try:
        _seconds(event["at"])
    except (ValueError, OverflowError, OSError):
        return False
    subject, claim, evidence = event.get("subject"), event.get("claim"), event.get("evidence")
    if not (_stored_text(subject, SUBJECT_MAX) and _stored_text(claim, CLAIM_MAX)
            and isinstance(event.get("key"), str) and _stored_text(event.get("id"), ID_MAX)):
        return False
    # The key is derived, never trusted: a line whose key does not match its own text would
    # attach a verdict to another claim. The text is known to encode, so deriving cannot fail.
    if event["key"] != claim_key(subject, claim):
        return False
    return (event.get("verdict") in model.VERDICTS and event.get("level") in model.LEVEL_ORDER
            and event.get("importance") in model.IMPORTANCE_ORDER
            and event.get("volatility") in model.VOLATILITY_ORDER
            and isinstance(evidence, list) and len(evidence) <= EVIDENCE_MAX_ITEMS
            and all(_stored_text(item, EVIDENCE_ITEM_MAX) for item in evidence)
            and "attestation" in event and _well_formed_attestation(event["attestation"])
            and _well_formed_actuality(event))


def _well_formed_actuality(event: dict) -> bool:
    """The optional keys are absent or what the writer writes; a line that only looks dated is skipped."""
    if not all(_stored_moment(event[name]) for name in MOMENTS if name in event):
        return False
    if "supersedes" not in event:
        return True
    replaced = event["supersedes"]
    return (isinstance(replaced, str) and bool(KEY.fullmatch(replaced)) and replaced != event["key"]
            and event["verdict"] == "confirmed")


def _well_formed_attestation(attestation: object) -> bool:
    if attestation is None:
        return True
    return (isinstance(attestation, dict) and set(attestation) == {"contract_revision", "result_sha256"}
            and all(value is None or (isinstance(value, str) and bool(HEX64.fullmatch(value)))
                    for value in attestation.values()))


@dataclass(frozen=True)
class Claim:
    """Every verdict recorded for one key, oldest first."""

    key: str
    events: tuple[dict, ...]
    # The verdict of another claim that replaces this one now (``replacements``), or None.
    replaced_by: dict | None = None

    @property
    def subject(self) -> str:
        return self.events[-1]["subject"]

    @property
    def text(self) -> str:
        return self.events[-1]["claim"]

    def verdicts(self) -> list[model.Verdict]:
        return [model.Verdict(at=_seconds(event["at"]), verdict=event["verdict"], level=event["level"],
                              volatility=event["volatility"], importance=event["importance"],
                              evidence_at=_evidence_at(event),
                              valid_until=_seconds(event["valid_until"]) if "valid_until" in event else None)
                for event in self.events]

    def assess(self, now: float) -> model.Assessment:
        return model.assess(self.verdicts(), now)


def _evidence_at(event: dict) -> float | None:
    """The moment a verdict's evidence speaks of: the earlier of the dates it gave, if any."""
    given = [_seconds(event[name]) for name in EVIDENCE_DATES if name in event]
    return min(given) if given else None


def _in_order(claim: Claim, optional: dict, verdict: str) -> None:
    """Refuse an evidence date before the newest evidence ``claim`` holds and not on its UTC day.

    The filter only moves forward, so older evidence could not be put in its place, and every
    rule that weighed it where the filter stands was an approximation. On the newest evidence's
    UTC day a date is taken, and the filter reads it at that newest moment: a date alone is
    00:00 UTC, and a reading a little before a verdict of the same day is that day's news.
    The refusal names only the dates that are too old, so that a caller who follows it keeps a
    date that is in order. A verdict without dates says the claim was checked when it was
    recorded. A refutation may still go in without its old dates: it can only make the claim
    less usable, and dropping it would hide the check. A confirmation may not, since without
    its dates it would lift a replacement or renew a validity that ended on evidence that is
    old; it goes in after a fresh check, which for an old ``source_date`` means another route
    than that source, because reading the source again returns the same date.
    """
    given = {name: _seconds(optional[name]) for name in EVIDENCE_DATES if name in optional}
    if not given:
        return
    newest = max(verdict.evidence_time for verdict in claim.verdicts())
    day = newest // model.SECONDS_PER_DAY
    old = [name for name, seconds in given.items() if seconds < newest and seconds // model.SECONDS_PER_DAY != day]
    if not old:
        return
    ways = []
    if "observed_at" in old:
        ways.append("check again and record the new reading" if verdict == "confirmed" else
                    "check again and record the new reading, or record the same verdict without observed_at")
    if "source_date" in old:
        ways.append("reading that source again returns the same date, so check the claim another way and record "
                    "that" if verdict == "confirmed" else
                    "a source whose own date is that old goes in without source_date, since reading it again "
                    "returns the same date")
    named = " and ".join(f"{name} {optional[name]}" for name in old)
    raise ClaimError("invalid_request", f"{named} {'is' if len(old) == 1 else 'are'} before {_iso(newest)}, the "
                                        "newest evidence this claim holds, and not on its UTC day, so this "
                                        f"evidence cannot be put in its place: {'; '.join(ways)}")


def replacements(events: list[dict]) -> dict[str, dict]:
    """For each replaced claim's key, the verdict that replaces it now, in the store's order.

    A verdict that names a claim in ``supersedes`` replaces it until a later confirmation
    of that claim lifts the pointer (``_lifts``): direct evidence that it holds again
    outranks an older pointer. Every naming verdict is a confirmation of its own claim and
    lifts that claim's pointer, so the claims that replace one another never form a cycle
    and following the pointers always ends.
    """
    pointers: dict[str, dict] = {}
    for event in events:
        naming = pointers.get(event["key"])
        if naming is not None and event["verdict"] == "confirmed" and _lifts(event, naming):
            del pointers[event["key"]]
        if "supersedes" in event:
            pointers[event["supersedes"]] = event
    return pointers


def _lifts(confirmation: dict, naming: dict) -> bool:
    """Whether a confirmation of a replaced claim says that it holds again.

    Not when its evidence is dated before the replacement was recorded: that is what the
    replacement already took into account. The earlier of the verdict's two dates counts,
    and a date after the verdict's own time counts as that time, as the filter reads them,
    so a fresh reading of an older source does not lift either. A verdict that itself replaces another claim always lifts, which is what keeps
    the pointers free of cycles.
    """
    if "supersedes" in confirmation:
        return True
    evidence_at = _evidence_at(confirmation)
    if evidence_at is None:
        return True
    return min(evidence_at, _seconds(confirmation["at"])) >= _seconds(naming["at"])


def _pointer(replaced_by: dict | None) -> dict | None:
    """What a replaced claim says about its replacement: enough to read it next."""
    if replaced_by is None:
        return None
    return {"key": replaced_by["key"], "subject": replaced_by["subject"], "claim": replaced_by["claim"],
            "at": replaced_by["at"]}


def view(claim: Claim, assessment: model.Assessment) -> dict:
    """The compact form of a claim's state, as both tools return it.

    A replaced claim is usable for nothing, whatever its own verdicts say: the reader is
    sent to ``superseded_by`` instead of reusing a statement that another one replaced.

    Its dates (``src/actuality.py``) are stated against the moment the assessment was carried
    to: ``as_of`` is the newest verdict, which is what the claim's age and ``freshness`` count from.
    """
    return {
        "key": claim.key,
        "subject": claim.subject,
        "claim": claim.text,
        "state": assessment.state,
        "confidence": round(assessment.confidence, 4),
        "confidence_at_last_check": round(assessment.settled, 4),
        "level": assessment.level,
        "families": list(assessment.families),
        "importance": assessment.importance,
        "usable_for": [] if claim.replaced_by is not None else list(assessment.usable_for),
        "revalidate_at": None if assessment.revalidate_at is None else _iso(assessment.revalidate_at),
        "checks": assessment.checks,
        "confirmed": assessment.confirmed,
        "refuted": assessment.refuted,
        "last_verdict": assessment.last_verdict,
        "last_checked": _iso(assessment.last_at),
        "last_surprise": round(assessment.surprise, 4),
        "evidence_as_of": None if assessment.evidence_at is None else _iso(assessment.evidence_at),
        "valid_until": None if assessment.valid_until is None else _iso(assessment.valid_until),
        "expired": assessment.expired,
        "superseded_by": _pointer(claim.replaced_by),
        **actuality.dates(assessment.last_at, actuality.LAST_VERDICT, assessment.as_of),
        "freshness": round(model.freshness(assessment.last_at, assessment.revalidate_at, assessment.as_of), 4),
    }


def history_view(claim: Claim, limit: int) -> list[dict]:
    """The newest ``limit`` verdicts of a claim, newest first; an optional key it lacks reads None."""
    return [{**{key: event[key] for key in ("id", "at", "verdict", "level", "importance", "volatility",
                                            "evidence", "attestation")},
             **{key: event.get(key) for key in (*MOMENTS, "supersedes")}}
            for event in reversed(claim.events[-limit:])]


class ClaimStore:
    """The verdicts of one workspace."""

    DIRECTORY = ("data", "claims")

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.directory = self.root / "data" / "claims"
        self.path = self.directory / STORE_FILE
        self.clock = clock

    # --- reading -------------------------------------------------------------------

    def _events(self) -> list[dict]:
        with safe_store.store_directory(self.root, self.DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return []
            return self._read(directory)

    def _read(self, directory) -> list[dict]:
        with safe_store.store_file(directory, STORE_FILE, os.O_RDONLY, "rb", private=False) as handle:
            if handle is None:
                return []
            return self._parse(handle.read(MAX_STORE_BYTES + 1))

    def _parse(self, raw: bytes) -> list[dict]:
        return safe_store.read_records(raw, MAX_STORE_BYTES, self.path, keep=_well_formed)

    @staticmethod
    def _group(events: list[dict]) -> dict[str, "Claim"]:
        grouped: dict[str, list[dict]] = {}
        for event in events:
            grouped.setdefault(event["key"], []).append(event)
        replaced = replacements(events)
        return {key: Claim(key, tuple(items), replaced.get(key)) for key, items in grouped.items()}

    def claims(self) -> dict[str, Claim]:
        return self._group(self._events())

    def get(self, key: str) -> Claim | None:
        if not KEY.fullmatch(key):
            raise ClaimError("invalid_request", "key is 16 lowercase hexadecimal characters")
        return self.claims().get(key)

    def search(self, *, query: str | None = None, state: str | None = None,
               now: float | None = None) -> list[tuple[Claim, model.Assessment]]:
        """Claims whose subject or text contains ``query`` and whose state is ``state``.

        Newest verdict first; with ``state`` set, the earliest revalidation first, so
        the list reads as a work queue. Either way the claims that another one replaced
        come after the rest, in the same order among themselves.
        """
        if state is not None:
            _choice("state", state, STATES)
        now = self.clock() if now is None else now
        needle = normalize(query) if query else None
        matches = []
        for claim in self.claims().values():
            if needle and needle not in normalize(claim.subject) and needle not in normalize(claim.text):
                continue
            assessment = claim.assess(now)
            if state is not None and assessment.state != state:
                continue
            matches.append((claim, assessment))
        if state is None:
            matches.sort(key=lambda pair: pair[1].last_at, reverse=True)
        else:
            matches.sort(key=lambda pair: (pair[1].revalidate_at is None, pair[1].revalidate_at or 0.0))
        matches.sort(key=lambda pair: pair[0].replaced_by is not None)  # stable: only the replaced move
        return matches

    # --- writing -------------------------------------------------------------------

    def record(self, *, subject: object, claim: object, verdict: object, level: object,
               importance: object = "load_bearing", volatility: object = "normal",
               evidence: object = None, contract_revision: object = None,
               result_sha256: object = None, observed_at: object = None, source_date: object = None,
               valid_until: object = None, supersedes: object = None) -> dict:
        """Append one verdict and return the claim's state before and after it.

        A refused request appends nothing. Everything the request alone decides is checked
        before the store is opened for writing; the claim that ``supersedes`` names is looked
        for in a read of its own, which is enough because the store only grows. Under the lock
        come the checks against the claim as stored: its evidence order (``_in_order``) and the
        end of validity against the time the verdict gets.
        """
        subject = _text("subject", subject, SUBJECT_MAX)
        claim = _text("claim", claim, CLAIM_MAX)
        verdict = _choice("verdict", verdict, model.VERDICTS)
        if level == "V0":
            raise ClaimError("invalid_request", "V0 is the model's own words and validates nothing; "
                                                "record a verdict once a source, a command or a reviewer backs it")
        level = _choice("level", level, model.LEVEL_ORDER)
        importance = _choice("importance", importance, model.IMPORTANCE_ORDER)
        volatility = _choice("volatility", volatility, model.VOLATILITY_ORDER)
        evidence = _evidence(evidence)
        attestation = _attestation(contract_revision, result_sha256)
        key = claim_key(subject, claim)
        optional = self._moments(observed_at, source_date, valid_until)
        replaced = self._replaced(_supersedes(supersedes, key, verdict))
        if replaced is not None:
            optional["supersedes"] = replaced.key
        with safe_store.store_directory(self.root, self.DIRECTORY, create=True, private=True) as directory, \
                safe_store.store_file(directory, STORE_FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND, "r+b",
                                      private=True) as handle, \
                safe_store.exclusive(handle, self.path):
            handle.seek(0)
            stored = self._parse(handle.read(MAX_STORE_BYTES + 1))
            existing = self._group(stored).get(key)
            # Never earlier than the newest verdict, so the filter's time only moves forward.
            now = self.clock()
            if existing is not None:
                _in_order(existing, optional, verdict)
                now = max(now, _seconds(existing.events[-1]["at"]))
            if "valid_until" in optional and _seconds(optional["valid_until"]) <= now:
                # ``now`` is the newest verdict's time when the clock is behind it.
                raise ClaimError("invalid_request", f"valid_until {optional['valid_until']} is not after "
                                                    f"the time this verdict gets, {_iso(now)}")
            before = existing.assess(now) if existing is not None else None
            event = {"v": FORMAT_VERSION, "id": uuid.uuid4().hex[:12], "key": key, "at": _iso(now),
                     "subject": subject, "claim": claim, "verdict": verdict, "level": level,
                     "importance": importance, "volatility": volatility, "evidence": evidence,
                     "attestation": attestation, **optional}
            line = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            safe_store.append_line(handle, line, MAX_STORE_BYTES, self.path)
            updated = Claim(key, (existing.events if existing else ()) + (event,),
                            replacements([*stored, event]).get(key))
        after = updated.assess(_seconds(event["at"]))
        result = {
            "status": "recorded",
            "event_id": event["id"],
            "contradiction": after.contested,
            "predictive": round(after.surprise, 4),
            "previous": None if before is None else {"state": before.state,
                                                     "confidence": round(before.confidence, 3)},
            "claim": view(updated, after),
        }
        if replaced is not None:
            result["replaced"] = {"key": replaced.key, "subject": replaced.subject, "claim": replaced.text}
        return result

    def _moments(self, observed_at: object, source_date: object, valid_until: object) -> dict:
        """The optional moments of a verdict as the line stores them, checked against the clock."""
        now = self.clock()
        stored = {}
        for name, value in (("observed_at", observed_at), ("source_date", source_date)):
            seconds = _moment(name, value)
            if seconds is None:
                continue
            if seconds > now + FUTURE_TOLERANCE_SECONDS:
                raise ClaimError("invalid_request", f"{name} {_iso(seconds)} is in the future; "
                                                    "it dates evidence that was already read")
            stored[name] = _iso(seconds)
        seconds = _moment("valid_until", valid_until)
        if seconds is not None:
            if seconds <= now:
                raise ClaimError("invalid_request", f"valid_until {_iso(seconds)} is not in the future "
                                                    "(a date alone is 00:00 UTC of that day); "
                                                    "record what holds now")
            stored["valid_until"] = _iso(seconds)
        return stored

    def _replaced(self, key: str | None) -> Claim | None:
        """The stored claim that ``supersedes`` names; one the store does not hold is refused."""
        if key is None:
            return None
        found = self.claims().get(key)
        if found is None:
            raise ClaimError("invalid_request", f"supersedes names no claim in this store: {key}")
        return found

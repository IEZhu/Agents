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
# Advisory hint scans skip stores larger than 1 MiB so write and lookup latency stay bounded.
HINT_MAX_STORE_BYTES = 1024 * 1024
KEY = re.compile(r"[0-9a-f]{16}")
HEX64 = re.compile(r"[0-9a-f]{64}")
STORE_FILE = "claims.jsonl"
STATES = ("supported", "stale", "contested", "uncertain", "refuted")
_ASCII_TOKEN = re.compile(r"[a-z0-9][a-z0-9_./:-]{2,}")
_TOKEN_PART = re.compile(r"[a-z0-9_]{3,}")
_HINT_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "are", "was", "were",
    "has", "have", "had", "not", "but", "can", "will", "all", "any", "its", "only",
    "when", "where", "which", "while", "after", "before", "under", "over", "each",
    "both", "does", "did", "done", "use", "used", "using", "uses", "new", "one", "two",
    "may", "must", "should", "without", "within", "still", "always", "never",
})


def _english_tokens(text: str) -> set[str]:
    """Lowercase ASCII tokens for advisory claim matching (paths, identifiers, English words)."""
    lowered = normalize(text)
    tokens: set[str] = set()
    for match in _ASCII_TOKEN.findall(lowered):
        cleaned = match.strip(".:/-")
        if len(cleaned) >= 3 and cleaned not in _HINT_STOPWORDS:
            tokens.add(cleaned)
        for part in _TOKEN_PART.findall(cleaned):
            if len(part) >= 3 and part not in _HINT_STOPWORDS:
                tokens.add(part)
    return tokens


def _hint_summary(claim: "Claim", assessment: model.Assessment) -> dict:
    return {
        "key": claim.key,
        "subject": claim.subject,
        "claim": claim.text,
        "state": assessment.state,
        "confidence": round(assessment.confidence, 4),
    }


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
            and "attestation" in event and _well_formed_attestation(event["attestation"]))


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

    @property
    def subject(self) -> str:
        return self.events[-1]["subject"]

    @property
    def text(self) -> str:
        return self.events[-1]["claim"]

    def verdicts(self) -> list[model.Verdict]:
        return [model.Verdict(at=_seconds(event["at"]), verdict=event["verdict"], level=event["level"],
                              volatility=event["volatility"], importance=event["importance"])
                for event in self.events]

    def assess(self, now: float) -> model.Assessment:
        return model.assess(self.verdicts(), now)


def view(claim: Claim, assessment: model.Assessment) -> dict:
    """The compact form of a claim's state, as both tools return it.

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
        "usable_for": list(assessment.usable_for),
        "revalidate_at": None if assessment.revalidate_at is None else _iso(assessment.revalidate_at),
        "checks": assessment.checks,
        "confirmed": assessment.confirmed,
        "refuted": assessment.refuted,
        "last_verdict": assessment.last_verdict,
        "last_checked": _iso(assessment.last_at),
        "last_surprise": round(assessment.surprise, 4),
        **actuality.dates(assessment.last_at, actuality.LAST_VERDICT, assessment.as_of),
        "freshness": round(model.freshness(assessment.last_at, assessment.revalidate_at, assessment.as_of), 4),
    }


def history_view(claim: Claim, limit: int) -> list[dict]:
    """The newest ``limit`` verdicts of a claim, newest first."""
    return [{key: event[key] for key in ("id", "at", "verdict", "level", "importance", "volatility",
                                         "evidence", "attestation")}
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
        return {key: Claim(key, tuple(items)) for key, items in grouped.items()}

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
        the list reads as a work queue.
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
        return matches

    # --- advisory hints (read-only, size-capped, outside write locks) --------------

    def _events_for_hints(self) -> list[dict] | None:
        """Read events only when the store fits ``HINT_MAX_STORE_BYTES``; None skips hints."""
        try:
            with safe_store.store_directory(self.root, self.DIRECTORY, create=False, private=False) as directory:
                if directory is None:
                    return []
                with safe_store.store_file(directory, STORE_FILE, os.O_RDONLY, "rb", private=False) as handle:
                    if handle is None:
                        return []
                    if os.fstat(handle.fileno()).st_size > HINT_MAX_STORE_BYTES:
                        return None
                    raw = handle.read(HINT_MAX_STORE_BYTES + 1)
                    if len(raw) > HINT_MAX_STORE_BYTES:
                        return None
                    return self._parse(raw)
        except (StoreError, OSError):
            return None

    def related_claims(self, *, key: str, subject: str, claim_text: str,
                       limit: int = 3, now: float | None = None) -> list[dict]:
        """Other claims sharing the subject or English/path tokens with the newly recorded claim."""
        events = self._events_for_hints()
        if not events or limit <= 0:
            return []
        now = self.clock() if now is None else now
        norm_subject = normalize(subject)
        subject_tokens = _english_tokens(subject)
        claim_tokens = _english_tokens(claim_text)
        all_tokens = subject_tokens | claim_tokens
        scored: list[tuple[int, float, dict]] = []
        for candidate in self._group(events).values():
            if candidate.key == key:
                continue
            same_subject = normalize(candidate.subject) == norm_subject
            cand_claim_tokens = _english_tokens(candidate.text)
            cand_tokens = _english_tokens(candidate.subject) | cand_claim_tokens
            overlap = len(all_tokens & cand_tokens)
            claim_overlap = len(claim_tokens & cand_claim_tokens)
            if not ((same_subject and overlap >= 1) or (claim_overlap >= 1 and overlap >= 2)):
                continue
            score = (3 if same_subject else 0) + overlap
            assessment = candidate.assess(now)
            scored.append((score, assessment.last_at, _hint_summary(candidate, assessment)))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:limit]]

    def cited_claims_for_text(self, text: str, *, limit: int = 5, now: float | None = None) -> list[dict]:
        """Workspace claims referenced by subject, key or overlapping tokens in ``text``."""
        events = self._events_for_hints()
        if not events or limit <= 0 or not text:
            return []
        now = self.clock() if now is None else now
        norm_text = normalize(text)
        text_tokens = _english_tokens(text)
        scored: list[tuple[int, float, dict]] = []
        for candidate in self._group(events).values():
            norm_subj = normalize(candidate.subject)
            subj_match = len(norm_subj) >= 4 and norm_subj in norm_text
            key_match = candidate.key in norm_text
            cand_claim_tokens = _english_tokens(candidate.text)
            cand_all_tokens = _english_tokens(candidate.subject) | cand_claim_tokens
            claim_overlap = len(text_tokens & cand_claim_tokens)
            all_overlap = len(text_tokens & cand_all_tokens)
            if not (key_match or (subj_match and claim_overlap >= 1) or all_overlap >= 3):
                continue
            score = (5 if key_match else 0) + (3 if subj_match else 0) + all_overlap
            assessment = candidate.assess(now)
            scored.append((score, assessment.last_at, _hint_summary(candidate, assessment)))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:limit]]

    def stale_or_contested_counts(self, *, now: float | None = None) -> tuple[int, int]:
        """Count ``(stale, contested)`` claims in the workspace, or ``(0, 0)`` if skipped/empty."""
        events = self._events_for_hints()
        if not events:
            return (0, 0)
        now = self.clock() if now is None else now
        stale = 0
        contested = 0
        for candidate in self._group(events).values():
            state = candidate.assess(now).state
            if state == "stale":
                stale += 1
            elif state == "contested":
                contested += 1
        return (stale, contested)

    # --- writing -------------------------------------------------------------------

    def record(self, *, subject: object, claim: object, verdict: object, level: object,
               importance: object = "load_bearing", volatility: object = "normal",
               evidence: object = None, contract_revision: object = None,
               result_sha256: object = None) -> dict:
        """Append one verdict and return the claim's state before and after it."""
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
        with safe_store.store_directory(self.root, self.DIRECTORY, create=True, private=True) as directory, \
                safe_store.store_file(directory, STORE_FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND, "r+b",
                                      private=True) as handle, \
                safe_store.exclusive(handle, self.path):
            handle.seek(0)
            existing = self._group(self._parse(handle.read(MAX_STORE_BYTES + 1))).get(key)
            # Never earlier than the newest verdict, so the filter's time only moves forward.
            now = self.clock()
            if existing is not None:
                now = max(now, _seconds(existing.events[-1]["at"]))
            before = existing.assess(now) if existing is not None else None
            event = {"v": FORMAT_VERSION, "id": uuid.uuid4().hex[:12], "key": key, "at": _iso(now),
                     "subject": subject, "claim": claim, "verdict": verdict, "level": level,
                     "importance": importance, "volatility": volatility, "evidence": evidence,
                     "attestation": attestation}
            line = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            safe_store.append_line(handle, line, MAX_STORE_BYTES, self.path)
            updated = Claim(key, (existing.events if existing else ()) + (event,))
        after = updated.assess(_seconds(event["at"]))
        return {
            "status": "recorded",
            "event_id": event["id"],
            "contradiction": after.contested,
            "predictive": round(after.surprise, 4),
            "previous": None if before is None else {"state": before.state,
                                                     "confidence": round(before.confidence, 3)},
            "claim": view(updated, after),
        }

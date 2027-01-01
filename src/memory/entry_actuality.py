"""What an entry says about how current it is, and what a search does with it (#876).

``log_interaction(actuality=...)`` stores one small closed map in the entry's existing
``**Meta:**`` JSON line, under the reserved key ``metadata["actuality"]``, beside the turn
record (``src/memory/record.py``) and never merged into ``metadata`` itself:

- ``observed_at``: when the answer's content was observed to hold;
- ``source_date``: the date of the source the answer rests on;
- ``valid_until``: after when the content no longer holds;
- ``review_by``: when it should be checked again;
- ``supersedes``: the ids of the earlier entries this one replaces.

An entry's id hashes its intent, action and outcome (or its idempotency key), never its
metadata, so the same text has the same id with and without the map. A replacement is
declared by the entry that replaces: the replaced entry, its archive and every synced
segment stay byte for byte as they were, and readers derive the relation (``replacements``).

A semantic search then arranges its rows (``arrange``):

1. **Copies of one turn are folded.** Entries of one machine with the same intent, logged
   within ``COPY_WINDOW_SECONDS`` of the first of them, are answers to one request, unless
   their sessions, prompt ids or Stop-hook keys differ (``turn_keys``). One row stays, at the
   best rank any of them had. The turn's newest answer decides which: when an entry replaced
   it, that answer stays, so the row stands below what replaced it; otherwise the closest
   copy that no entry replaces stays. Of several answers logged in the turn's last second,
   the turn counts as replaced only when they all are, and then the one with the highest id
   stays, the latest in the order ``replacements`` gives entries of one second. The row lists
   the others in ``copies``, with their times, so a later answer to the same request is one
   ``read_history(entry_id=...)`` away.
2. **A replaced entry ranks below a listed entry that replaces it.** A replacement ranked
   below a row it replaces, directly or through a chain, moves up to that row's rank, and
   the rows tied to it by such chains move down within the ranks they hold between them
   (``exchange``). Rows that are in order stay, and a row tied to no other row keeps its
   rank. The replaced row names its replacements in ``superseded_by``, also one that is not
   among the rows. Nothing is hidden.

A search takes its rows from an index and their metadata from a second read of the journal
(``evidence``): a row whose revision that read does not find, after a rotation or a keyed
revision between the two, is a copy of no other row and replaces nothing.

``exchange`` knows nothing of journals: shared memory uses it for notes whose frontmatter
names the notes they replace (``src/memory/shared.py``).

``validate`` is strict, like a turn record's: a map with a wrong value is refused whole,
because an entry written without it could not get it later (the same text again is a
duplicate). ``stored`` reads a map back leniently, keeping the well-formed fields: a
journal can be edited by hand, and a segment comes from another machine.
"""
from __future__ import annotations

import datetime as _dt
import re
import sys
from types import SimpleNamespace
from typing import AbstractSet, Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from src.memory import record as turn_record

KEY = "actuality"
MOMENTS = ("observed_at", "source_date", "valid_until", "review_by")
FIELDS = (*MOMENTS, "supersedes")
MAX_SUPERSEDES = 16
# How long after its first answer a request's further answers still count as copies of one
# turn: long enough for a turn that a hook sent back or that went on after a status, short
# enough that the same request on another occasion is another turn. A default chosen without
# a measurement; tests pass their own.
COPY_WINDOW_SECONDS = 15 * 60
# Ids a row lists in ``copies`` and ``superseded_by``; ``copies_total`` counts the rest.
MAX_LISTED = 10
# The ``limit`` that makes a search rank its whole index: folding and exchanging need every
# candidate, since a copy or a replacement can rank anywhere below the page asked for.
WHOLE_INDEX = sys.maxsize

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ENTRY_ID = re.compile(r"[0-9a-f]{12}")
_MOMENT_RULE = ("an ISO 8601 date such as 2026-12-07, or a time with its UTC offset such as "
                "2026-12-07T13:24:14+00:00")
_SUPERSEDES_RULE = (f"a list of at most {MAX_SUPERSEDES} entry ids, each the 12 hexadecimal characters "
                    "read_history shows as an entry's id")


def _moment(value: Any) -> Optional[str]:
    """``value`` as it is stored: a calendar date as written, a time rewritten in UTC; else None."""
    if not isinstance(value, str):
        return None
    if _DATE.fullmatch(value):
        try:
            _dt.date.fromisoformat(value)
        except ValueError:  # no such day
            return None
        return value
    return turn_record.Time().check(value, KEY, [])


def _entry_ids(value: Any) -> Optional[List[str]]:
    """The distinct entry ids of ``value`` in its order, lowercased; None when it is no list of ids."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or len(value) > MAX_SUPERSEDES:
        return None
    out: List[str] = []
    for item in value:
        if not isinstance(item, str) or not _ENTRY_ID.fullmatch(item.lower()):
            return None
        if item.lower() not in out:
            out.append(item.lower())
    return out


def validate(value: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """``(map, [])`` to store, or ``(None, problems)``.

    A problem names the place and the rule, never the value or an unknown key's name. The
    map is empty when ``value`` holds nothing to store (``{}``, an empty ``supersedes``).
    """
    if not isinstance(value, dict):
        return None, [f"{KEY}: a JSON object with any of {', '.join(FIELDS)}"]
    problems: List[str] = []
    unknown = [key for key in value if key not in FIELDS]
    if unknown:
        # Counted, not named: a key is caller text.
        problems.append(f"{KEY}: {len(unknown)} key(s) it does not hold; allowed: {', '.join(FIELDS)}")
    out: Dict[str, Any] = {}
    for name in MOMENTS:
        if name in value:
            moment = _moment(value[name])
            if moment is None:
                problems.append(f"{KEY}.{name}: {_MOMENT_RULE}")
            else:
                out[name] = moment
    if "supersedes" in value:
        ids = _entry_ids(value["supersedes"])
        if ids is None:
            problems.append(f"{KEY}.supersedes: {_SUPERSEDES_RULE}")
        elif ids:
            out["supersedes"] = ids
    return (None, problems) if problems else (out, [])


def stored(metadata: Any) -> Dict[str, Any]:
    """The well-formed fields of an entry's ``metadata["actuality"]``; ``{}`` when it has none."""
    value = metadata.get(KEY) if isinstance(metadata, dict) else None
    if not isinstance(value, dict):
        return {}
    out: Dict[str, Any] = {}
    for name in MOMENTS:
        moment = _moment(value.get(name))
        if moment is not None:
            out[name] = moment
    ids = _entry_ids(value.get("supersedes"))
    if ids:
        out["supersedes"] = ids
    return out


def describe() -> str:
    """The tool argument's description, kept short because every tool listing carries it."""
    return ("How current: {observed_at, source_date, valid_until, review_by, supersedes: [entry ids]}; "
            "docs/memory.md#actuality. If refused, nothing is logged.")


def _seconds(timestamp: Any) -> Optional[float]:
    """A journal timestamp as POSIX seconds; None when it is no time. Without a zone it is UTC's."""
    if not isinstance(timestamp, str):
        return None
    try:
        moment = _dt.datetime.fromisoformat(timestamp)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_dt.timezone.utc)
        return moment.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def replacements(entries: Iterable[Any]) -> Dict[str, Tuple[str, ...]]:
    """``{replaced id: ids of the entries that replace it, newest first}`` as ``entries`` declare it.

    ``entries`` have ``id``, ``timestamp`` and ``metadata`` (``HistoryEntry``). A declaration
    counts unless it names its own entry or one that is known to be later than the entry that
    declares it: a replacement is written after what it replaces, and with that rule the
    relation among dated entries has no cycle. An id that names no entry here stays in the
    answer and matches no row.
    """
    entries = list(entries)
    declared = [(entry, named) for entry in entries if (named := stored(entry.metadata).get("supersedes"))]
    if not declared:
        return {}
    # Only the entries a declaration touches are dated: a journal has thousands, a search reads them all.
    touched = {entry.id for entry, _ in declared}.union(*(named for _, named in declared))
    times = {entry.id: _seconds(entry.timestamp) for entry in entries if entry.id in touched}
    found: Dict[str, List[Tuple[float, str]]] = {}
    for entry, named in declared:
        later = _seconds(entry.timestamp)  # the declaring copy's own time, not another copy's of its id
        for replaced in named:
            earlier = times.get(replaced)
            if replaced == entry.id:
                continue
            if later is not None and earlier is not None and (earlier, replaced) > (later, entry.id):
                continue
            found.setdefault(replaced, []).append((later if later is not None else float("-inf"), entry.id))
    return {replaced: tuple(entry_id for _, entry_id in sorted(set(by), reverse=True))
            for replaced, by in found.items()}


def _named(value: Any) -> str:
    """``value`` when it is a non-empty text, else ``""``: an id read from an entry's metadata."""
    return value if isinstance(value, str) and value else ""


def turn_keys(entries: Iterable[Any]) -> Dict[str, Tuple[str, ...]]:
    """``{entry id: key of its turn}`` of the entries whose metadata names the turn they answer.

    Entries with different keys are different turns whatever their intents say. A key holds:

    - the ``session_id`` of every entry that carries one, so entries of two sessions never fold;
    - the ``prompt_id``, which the Stop hook stores when the Stop input carries one
      (``src/memory/turn_log_hook.py``);
    - else, for an entry the Stop hook logged (``logged_by: stop_hook``), the key digest of its
      write receipt (``_agents_write``): the hook keeps one entry per turn, under a key made of
      the session's id and the id of the row that opened the turn.

    The key digest of the model's own ``log_interaction`` call is ignored: before #793 a turn a
    hook sent back was logged again under a fresh key, so copies of one turn carry different
    keys. An entry that names none of these has no key.
    """
    keys: Dict[str, Tuple[str, ...]] = {}
    for entry in entries:
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        session, prompt = _named(metadata.get("session_id")), _named(metadata.get("prompt_id"))
        turn: Tuple[str, ...] = ()
        if prompt:
            turn = ("prompt", prompt)
        elif metadata.get("logged_by") == "stop_hook":
            receipt = metadata.get("_agents_write")
            digest = _named(receipt.get("key_digest")) if isinstance(receipt, dict) else ""
            if digest:
                turn = ("key", digest)
        if session or turn:
            keys[entry.id] = (session, *turn)
    return keys


def evidence(rows: Sequence[Mapping[str, Any]], entries: Iterable[Any]) -> Tuple[List[Any], Set[str]]:
    """``(entries, unmatched)``: what ``replacements`` and ``turn_keys`` read for ranked ``rows``, and
    the ids of the rows whose revision ``entries`` lack.

    A search ranks an index, then reads the journal for the metadata its rows lack, and the journal
    can change between the two reads: a rotation moves entries out of what the second read covers,
    and a keyed revision replaces an entry under its id at a later time. So an entry counts for a
    row only in the revision the row shows, with its id and its time; another revision of that id
    is left out. A row without its revision is unmatched: it stands for an entry at the row's own
    time that declares nothing and names no turn, and ``arrange`` folds it with no other row.
    Entries no row shows count as read, each id in its latest copy, the one a read shows: a filter,
    a range or a later write kept them out of the rows, and an earlier copy of the same id, which
    may declare what the latest no longer does, never speaks for it.
    """
    shown = {row.get("id"): row.get("timestamp") for row in rows}
    entries = list(entries)
    latest = {entry.id: index for index, entry in enumerate(entries)}  # the journal's order: the last copy wins
    kept = [entry for index, entry in enumerate(entries)
            if (entry.timestamp == shown[entry.id] if entry.id in shown else latest[entry.id] == index)]
    unmatched = set(shown) - {entry.id for entry in kept}
    kept.extend(SimpleNamespace(id=entry_id, timestamp=shown[entry_id], metadata=None) for entry_id in unmatched)
    return kept, unmatched


def exchange(stands_for: Sequence[Sequence[str]], replaced_by: Mapping[str, Sequence[str]]) -> List[int]:
    """The order of ranked rows in which no row ranks above a row that replaces it.

    ``stands_for[i]`` holds the ids row ``i`` answers for, its own first: one id, or a folded
    row's id and those of its copies. A row is replaced by the rows that answer for an id
    replacing its own id, directly or through a chain. A chain goes on from a row by that row's
    own id, never by a copy folded into it, and passes through entries no row answers for. The
    answer lists the row indices in their new order.

    Rows that such chains tie together share out the ranks they hold, each row sorted by one
    key: the best of its own rank and the ranks of the listed ones it replaces, then the length
    of the longest chain of replacements leading from it up to a listed one that replaces it,
    zero when none does, the shorter first, then its own rank. So a replacement ranked below a
    row it replaces moves up to that row's rank and the rows after it move down within the same
    ranks; rows that are in order stay; and a row tied to no other row keeps its rank, also
    when an entry that is not among the rows replaces it. Rows that replace one another in a
    circle keep their ranks, and so do the rows they replace: no order satisfies them.
    ``replacements`` yields no circle among dated entries, and folding a turn into one row
    (``arrange``) adds none. Each declaration the rows reach is read once, so a long chain
    costs its length.
    """
    order = list(range(len(stands_for)))
    replaced = [index for index, ids in enumerate(stands_for) if ids and ids[0] in replaced_by]
    if not replaced:
        return order
    owner: Dict[str, int] = {}
    for index, ids in enumerate(stands_for):
        for entry_id in ids:
            owner.setdefault(entry_id, index)
    # A node is a row's index, or the id of an entry no row answers for, which only passes a chain on.
    nodes: List[Any] = list(replaced)
    reached: Set[Any] = set(replaced)
    above: Dict[Any, List[Any]] = {}  # node -> the nodes that replace it
    below: Dict[Any, List[Any]] = {}  # node -> the nodes it replaces
    for node in nodes:  # grows while it is walked: every node is read once
        own = stands_for[node][0] if isinstance(node, int) else node
        above[node] = sorted({owner.get(replacer, replacer) for replacer in replaced_by.get(own, ())} - {node},
                             key=str)
        for replacer in above[node]:
            below.setdefault(replacer, []).append(node)
            if replacer not in reached:
                reached.add(replacer)
                nodes.append(replacer)
    # Replacements first: a node is settled once every node that replaces it is. What a circle
    # holds back is never settled and keeps its rank.
    waits = {node: len(above[node]) for node in nodes}
    settled = [node for node in nodes if not waits[node]]
    for node in settled:  # grows while it is walked
        for lower in below.get(node, ()):
            waits[lower] -= 1
            if not waits[lower]:
                settled.append(lower)
    group: Dict[Any, Any] = {}  # union-find over the settled nodes that a row ties together

    def root(node: Any) -> Any:
        while group[node] != node:
            group[node] = group[group[node]]
            node = group[node]
        return node

    depth: Dict[Any, int] = {}  # node -> the longest chain of replacements from it up to a row
    tied: Dict[Any, bool] = {}  # node -> whether it is a row or has a row above it
    for node in settled:
        group[node] = node
        # An entry with no row above it ends no chain up to a row: it adds no length either.
        depth[node] = 1 + max((depth[replacer] for replacer in above[node] if tied[replacer]), default=-1)
        tied[node] = isinstance(node, int)
        for replacer in above[node]:
            if tied[replacer]:  # an entry with no row above it ties nothing together
                tied[node] = True
                group[root(replacer)] = root(node)
    counts: Dict[Any, int] = {}  # node -> the best rank among the node and the rows it replaces
    for node in reversed(settled):
        counts[node] = min([node if isinstance(node, int) else len(stands_for),
                            *(counts[lower] for lower in below.get(node, ()) if lower in counts)])
    members: Dict[Any, List[int]] = {}
    for node in settled:
        if isinstance(node, int):
            members.setdefault(root(node), []).append(node)
    for rows in members.values():
        if len(rows) > 1:
            for position, index in zip(sorted(rows), sorted(rows, key=lambda row: (counts[row], depth[row], row))):
                order[position] = index
    return order


def _clusters(rows: Sequence[Mapping[str, Any]], window: float, turns: Mapping[str, Any],
              apart: AbstractSet[Any]) -> List[List[Tuple[float, int]]]:
    """The rows that are copies of one turn: per turn of two or more, ``(time, index)`` oldest first.

    An intent is compared as the journal stores it, on one line; only rows that share one are
    dated. A turn spans ``window`` from its first copy, so a request repeated for an hour is
    several turns, never one; rows whose entries ``turns`` gives different keys are apart, and so
    is every row whose id ``apart`` holds.
    """
    same: Dict[Tuple[Any, str, Any], List[int]] = {}
    for index, row in enumerate(rows):
        intent = row.get("intent")
        if intent and isinstance(intent, str) and row.get("id") not in apart:
            same.setdefault((row.get("machine"), intent, turns.get(row.get("id"))), []).append(index)
    clusters: List[List[Tuple[float, int]]] = []
    for indices in same.values():
        if len(indices) < 2:
            continue
        copies = sorted((moment, index) for index in indices
                        if (moment := _seconds(rows[index].get("timestamp"))) is not None)
        turn: List[Tuple[float, int]] = []
        for copy in copies:
            if turn and copy[0] - turn[0][0] > window:
                if len(turn) > 1:
                    clusters.append(turn)
                turn = []
            turn.append(copy)
        if len(turn) > 1:
            clusters.append(turn)
    return clusters


def arrange(rows: Sequence[Mapping[str, Any]], replaced_by: Mapping[str, Sequence[str]],
            window: float = COPY_WINDOW_SECONDS,
            turns: Optional[Mapping[str, Any]] = None,
            apart: AbstractSet[Any] = frozenset()) -> List[Mapping[str, Any]]:
    """Ranked search rows with the copies of one turn folded and replaced entries below their replacements.

    ``rows`` are best first, each with ``id``, ``timestamp``, ``intent`` and ``machine``;
    ``replaced_by`` is what ``replacements`` returned, ``turns`` what ``turn_keys`` did and
    ``apart`` the ids of rows that fold with no other, those ``evidence`` left unmatched. A
    folded row gains ``copies`` (``[{id, timestamp}]``, newest first, at most ``MAX_LISTED``;
    ``copies_total`` when there are more), a replaced one ``superseded_by`` (ids, newest first,
    at most ``MAX_LISTED``; a replacement that a filter kept out of the rows is named all the
    same). A row that gains nothing is returned as it was given, and none is changed. The
    module's text states both rules.
    """
    folded: Dict[int, List[int]] = {}  # the row that stays -> the rows folded into it
    place: Dict[int, int] = {}  # the row that stays -> the best rank of its turn
    dropped: Set[int] = set()
    for cluster in _clusters(rows, window, turns or {}, apart):
        indices = [index for _, index in cluster]
        current = [index for index in indices if rows[index].get("id") not in replaced_by]
        newest = [index for moment, index in cluster if moment == cluster[-1][0]]
        # The newest answer speaks for the turn: current, the closest copy that is still current
        # stays; replaced, it stays itself and takes the row below what replaced it. Of several
        # answers of that last second, the one with the highest id: an entry replaces one of its
        # own second only when that one's id is lower (``replacements``), so no copy of the turn
        # replaces it through dated entries, directly or through a chain, and its row joins no
        # circle with a row that replaces it.
        if any(index in current for index in newest):
            kept = min(current)
        else:
            kept = max(newest, key=lambda index: str(rows[index].get("id")))
        folded[kept] = [index for index in indices if index != kept]
        place[kept] = min(indices)
        dropped.update(folded[kept])
    ranked: Sequence[int] = range(len(rows))
    if dropped:
        ranked = sorted((index for index in ranked if index not in dropped),
                        key=lambda index: place.get(index, index))
    stands_for = [[rows[index].get("id"), *(rows[copy].get("id") for copy in folded.get(index, ()))]
                  for index in ranked]
    out: List[Mapping[str, Any]] = []
    for position in exchange(stands_for, replaced_by):
        index = ranked[position]
        copies = folded.get(index)
        replacers = replaced_by.get(rows[index].get("id"))
        if not copies and not replacers:
            # Only a marked row is copied: a search ranks its whole index, and most rows pass through.
            out.append(rows[index])
            continue
        marks: Dict[str, Any] = {}
        if copies:
            # By the moment each copy stands for, as its turn was dated: a time's text keeps its offset.
            copies = sorted(copies, key=lambda copy: _seconds(rows[copy].get("timestamp")), reverse=True)
            marks["copies"] = [{"id": rows[copy].get("id"), "timestamp": rows[copy].get("timestamp")}
                               for copy in copies[:MAX_LISTED]]
            if len(copies) > MAX_LISTED:
                marks["copies_total"] = len(copies)
        if replacers:
            marks["superseded_by"] = list(replacers[:MAX_LISTED])
        out.append({**rows[index], **marks})
    return out


__all__ = [
    "COPY_WINDOW_SECONDS", "FIELDS", "KEY", "MAX_LISTED", "MAX_SUPERSEDES", "MOMENTS", "WHOLE_INDEX",
    "arrange", "describe", "evidence", "exchange", "replacements", "stored", "turn_keys", "validate",
]

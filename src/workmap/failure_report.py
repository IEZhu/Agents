"""Report how often each failure class was tagged on a workspace's work maps, per period.

Reads every map log in ``<workspace>/data/workmap/`` and never writes one. A parent tags a node
that is neither accepted nor done with ``workmap_update``: ``update_node`` with ``failure_class``, one of
``FAILURE_CLASSES``. A tagged failure is the span in which a node carries a class:

- it starts at the event that tags an untagged node, and that event's time dates it;
- a tag set again before the span ends corrects its class, and the last one counts;
- it ends where the map clears the class (``ends_failure``): a package starts the node's next
  attempt, or the parent accepts the node or marks it done. A node that fails and is tagged
  again counts again.

Only committed events count, as in every view of a map. Failures are grouped into periods of
``--days`` days (14 by default), counted in UTC from Monday 1970-01-05: no boundary depends on
what the maps hold, and a 7-day period is a calendar week. A failure whose first tag has no
readable time is counted as ``undated``. Printed per period, the newest first: each class tagged
in it, the number of failures and their share of the period's failures.

The report is evidence only. Its shares are of the tagged failures: a failure nobody tagged is in
none of them, and nothing here says how many there are. A class is the parent model's own reading
of a failure and never a gate: decide on shares that hold from period to period, and spot-check
single tags against the nodes they name, which ``--json`` lists with the revision of each first
tag.

    python -m src.workmap.failure_report --workspace /path/to/repository
    python -m src.workmap.failure_report --workspace /path/to/repository --days 7 --json
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, replace
import datetime as dt
import json
from pathlib import Path
import sys

from src import graph_storage
from src.safe_store import StoreError
from src.workmap.store import DIRECTORY, WorkmapStore, _is_stamp, ends_failure, map_key

# Two weeks: the window the first reading of the distribution is taken over.
PERIOD_DAYS = 14
MAX_PERIOD_DAYS = 366
# Where the periods count from, as a day number: a Monday, and no date found in a log.
ORIGIN = dt.date(1970, 1, 5).toordinal()
FIRST_DAY, LAST_DAY = dt.date.min.toordinal(), dt.date.max.toordinal()
UNDATED = "undated"


@dataclass(frozen=True)
class Failure:
    """One tagged failure: its node, the class the node held last, and the time and revision of
    the event that tagged it first (the store's own UTC stamp, or None for an event without a
    readable one)."""

    task_id: str
    node: str
    failure_class: str
    at: str | None
    rev: int


def map_failures(task_id: str, commits: list[list[dict]]) -> list[Failure]:
    """The tagged failures in one map's applied commits, ended ones first, then those still open."""
    open_spans: dict[str, Failure] = {}
    ended: list[Failure] = []
    for commit in commits:
        for event in commit:
            node = event.get("id")
            if event.get("op") == "update_node" and "failure_class" in event:
                span = open_spans.get(node)
                open_spans[node] = (replace(span, failure_class=event["failure_class"]) if span is not None
                                    else Failure(task_id, node, event["failure_class"],
                                                 event["at"] if _is_stamp(event.get("at")) else None,
                                                 event["rev"]))
            # After the tag, as the fold applies them: an event that ends a failure clears the class.
            if ends_failure(event) and node in open_spans:
                ended.append(open_spans.pop(node))
    return ended + list(open_spans.values())


def read_failures(workspace: Path) -> tuple[list[Failure], int, list[str]]:
    """Every tagged failure in the workspace's maps, the number of maps read, and the map files
    that could not be read: one the store refuses (a link, a log above the size cap) or one the
    system does (another account's file)."""
    store = WorkmapStore(workspace)
    names, _ = store.newest(limit=sys.maxsize)
    failures: list[Failure] = []
    maps, unreadable = 0, []
    for name in sorted(names):
        try:
            task_id, commits = store.applied_commits(name)
        except (StoreError, OSError):
            unreadable.append(name)
            continue
        # A file holds the map of the task id it is named after, as in the list of maps.
        fname = name.rsplit("/", 1)[-1]
        if task_id is None or graph_storage.extract_key(fname) != map_key(task_id):
            continue
        maps += 1
        failures += map_failures(task_id, commits)
    return failures, maps, unreadable


def _day(failure: Failure) -> int | None:
    """The failure's UTC day as a day number, or None for an undated one."""
    return dt.date.fromisoformat(failure.at[:10]).toordinal() if failure.at else None


def _classes(failures: list[Failure]) -> list[dict]:
    counts = Counter(failure.failure_class for failure in failures)
    return [{"class": name, "count": count, "share": round(count / len(failures), 3)}
            for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def summarize(failures: list[Failure], days: int = PERIOD_DAYS) -> dict:
    """The failures per period and class.

    A period is ``days`` days long; periods count in UTC from ``ORIGIN`` and come newest first,
    without the periods that hold no failure. The undated failures follow as a last period whose
    ``start`` and ``end`` are None. Within a period the classes come most frequent first, each with
    its share of the period's failures. A period at either end of the calendar is cut to it.
    """
    grouped: dict[int, list[Failure]] = {}
    for failure in failures:
        day = _day(failure)
        if day is not None:
            grouped.setdefault(ORIGIN + (day - ORIGIN) // days * days, []).append(failure)
    periods = []
    for start in sorted(grouped, reverse=True):
        periods.append({"start": dt.date.fromordinal(max(start, FIRST_DAY)).isoformat(),
                        "end": dt.date.fromordinal(min(start + days - 1, LAST_DAY)).isoformat(),
                        "tagged": len(grouped[start]), "classes": _classes(grouped[start])})
    undated = [failure for failure in failures if failure.at is None]
    if undated:
        periods.append({"start": None, "end": None, "tagged": len(undated), "classes": _classes(undated)})
    return {"period_days": days, "tagged": len(failures), "periods": periods}


def format_table(summary: dict, maps: int, unreadable: list[str]) -> str:
    lines = [f"tagged failures: {summary['tagged']}; work maps read: {maps}; "
             f"period: {summary['period_days']} days (UTC)"]
    header = ("period", "class", "failures", "share")
    table = [header] + [(f"{period['start']}..{period['end']}" if period["start"] else UNDATED, row["class"],
                         str(row["count"]), f"{row['share']:.0%}")
                        for period in summary["periods"] for row in period["classes"]]
    if len(table) > 1:
        widths = [max(len(line[column]) for line in table) for column in range(len(header))]
        lines += ["  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in table]
    if unreadable:
        lines.append(f"{len(unreadable)} map files could not be read: {', '.join(unreadable)}")
    lines.append("Evidence only: the shares are of tagged failures, and a failure nobody tagged is in none of "
                 "them. A class is the parent model's reading, never a gate; decide on shares that hold from "
                 "period to period.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.workmap.failure_report",
                                     description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", type=Path, default=Path.cwd(),
                        help="the repository whose work maps to read (default: the current directory)")
    parser.add_argument("--days", type=int, default=PERIOD_DAYS,
                        help=f"the length of a period in days, 1 to {MAX_PERIOD_DAYS} (default: {PERIOD_DAYS})")
    parser.add_argument("--json", action="store_true",
                        help="print the summary as JSON, with every tagged failure")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= MAX_PERIOD_DAYS:
        parser.error(f"--days is 1 to {MAX_PERIOD_DAYS}")
    try:  # a path the system refuses ends the run like a store that does, not in a traceback
        workspace = args.workspace.resolve()
        if not any(workspace.joinpath(*loc.parts).is_dir()
                   for loc in graph_storage.locations(workspace, "workmap")):
            parser.error(f"no work maps in {workspace}: no {'/'.join(DIRECTORY)} directory; a session in a "
                         "linked worktree keeps its maps in the main checkout")
        failures, maps, unreadable = read_failures(workspace)
    except (StoreError, OSError) as error:
        parser.error(f"cannot read the work maps of {args.workspace}: {error}")
    failures.sort(key=lambda failure: (failure.at is None, failure.at or "", failure.task_id, failure.rev))
    summary = summarize(failures, args.days)
    if args.json:
        print(json.dumps({"workspace": str(workspace), "maps": maps, "unreadable": unreadable, **summary,
                          "failures": [asdict(failure) for failure in failures]}, indent=2))
    else:
        print(format_table(summary, maps, unreadable))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

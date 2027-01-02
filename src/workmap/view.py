"""Text views of a work map: what the parent reads instead of the event log or the results."""
from __future__ import annotations

from collections import Counter

from src.workmap.store import (BUILDS_ON, LEVELS, EdgeIndex, WorkMap, WorkmapError, is_ready, is_stale,
                                required_level, settled, usage_spent)

DEFAULT_BUDGET = 3_000
MIN_BUDGET = 500
MAX_BUDGET = 8_000
NODE_BUDGET = 2_000
QUESTION_MAX = 300
LIST_MAX = 10
STALLS = "loops and stalls"
STALL_MAX = 200  # characters of one node's line under that heading
ATTENTION = ("needs_attention", "disputed")
WAITING = ("planned", "blocked")  # the statuses a carried node arrives with
# The statuses the outcome line counts as set aside. done needs a reason as these do, but it is work
# done outside the map, which the line counts apart.
SET_ASIDE = ("refuted", "superseded", "blocked")
MORE = "more nodes: read them with since or node"
MORE_MAPS = "more maps: name a task_id to read one"
# Stands in for the outcome line when the budget cannot hold it, so that a view without the line
# still means that nothing is accepted, done or set aside.
OUTCOME_UNFIT = "outcome: read the map with a larger budget"
# How a status reads where its name alone would mislead: done is work done before the map or outside
# it, which no worker of the map checked, so it never reads as a checked result.
WORDS = {"done": "done outside"}


def word(status: str) -> str:
    return WORDS.get(status, status)


def _ids(values: list[str]) -> str:
    shown = ", ".join(values[:LIST_MAX])
    more = f" and {len(values) - LIST_MAX} more" if len(values) > LIST_MAX else ""
    return shown + more if shown else "none"


def _listing(label: str, ids: list[str], room: int) -> str:
    """``label: a, b and N more``, naming as many of the first ten ids as fit in ``room``."""
    if not ids:
        return f"{label}: none"
    for count in range(min(len(ids), LIST_MAX), 0, -1):
        more = len(ids) - count
        line = f"{label}: {', '.join(ids[:count])}" + (f" and {more} more" if more else "")
        if len(line) <= room:
            return line
    return f"{label}: {len(ids)} more"


def _footer(ready: list[str], attention: list[str], room: int,
            stalls: dict[str, list[str]] | None = None) -> list[str]:
    """The ready and needs-attention lines within ``room`` characters, newline included:
    each list gets half, and what one leaves the other may use.

    A node that loops or stalls needs the parent too: the attention list names it after the
    others, and the lines under the two lists say why. Those lines take their room out of
    the same ``room`` first, a third of it at most.
    """
    room -= 1
    block = _stall_lines(stalls, room // 3)
    room -= sum(len(line) + 1 for line in block)
    named = set(attention)
    attention = attention + [node_id for node_id in stalls or () if node_id not in named]
    first = _listing("ready", ready, room // 2)
    second = _listing("needs attention", attention, room - len(first))
    return [_listing("ready", ready, room - len(second)), second] + block


def _stall_lines(stalls: dict[str, list[str]] | None, room: int) -> list[str]:
    """What ``stalls.signals`` found, for the parent to act on: a heading that counts the nodes,
    then one line per node with its reasons, as many as fit in ``room`` characters with their
    newlines, and how many more there are. Nothing for a map without any, whose view is then
    what it was."""
    if not stalls:
        return []
    heading = f"{STALLS}: {len(stalls)} node{'' if len(stalls) == 1 else 's'}"
    entries = [_cut(f"- {node_id}: {'; '.join(reasons)}", STALL_MAX) for node_id, reasons in stalls.items()]
    kept: list[str] = []
    used = len(heading) + 1
    for index, entry in enumerate(entries):
        rest = len(entries) - index - 1
        note = len(f"- and {rest} more") + 1 if rest else 0
        if used + len(entry) + 1 + note > room:
            break
        kept.append(entry)
        used += len(entry) + 1
    rest = len(entries) - len(kept)
    return [heading] + kept + ([f"- and {rest} more"] if rest and kept else [])


def needs_attention(node: dict) -> bool:
    """A node the parent must act on: needs_attention, disputed, or validated, verified, accepted
    or done below the level its dependants need (an accepted critical node below V3 without V4, or
    a done one that needs V3 without it), which neither readies them nor changes on its own."""
    return node["status"] in ATTENTION or (node["status"] in BUILDS_ON and not settled(node))


def ordered(workmap: WorkMap, edges: EdgeIndex | None = None) -> list[dict]:
    """Nodes with every depends_on target before its dependant; ties keep creation order.

    Kahn's algorithm by rounds: each round places, in creation order, every node whose targets
    the earlier rounds placed, so one pass over the edges replaces a scan per node and round.
    """
    edges = EdgeIndex(workmap) if edges is None else edges
    position = {node_id: index for index, node_id in enumerate(workmap.nodes)}
    waiting = {node_id: len(set(edges.targets(node_id, "depends_on"))) for node_id in workmap.nodes}
    placed: set[str] = set()
    order: list[dict] = []
    level = [node_id for node_id in workmap.nodes if not waiting[node_id]]
    while len(placed) < len(workmap.nodes):
        if not level:  # a cycle cannot be written, but a damaged log must still render
            level = [node_id for node_id in workmap.nodes if node_id not in placed]
        for node_id in level:
            order.append(workmap.nodes[node_id])
            placed.add(node_id)
        following = []
        for node_id in level:
            for dependant in set(edges.sources(node_id, "depends_on")):
                if dependant in waiting and dependant not in placed:
                    waiting[dependant] -= 1
                    if not waiting[dependant]:
                        following.append(dependant)
        level = sorted(following, key=position.__getitem__)
    return order


def outcome(workmap: WorkMap, edges: EdgeIndex | None = None) -> str | None:
    """How much of the map's outcome rests on the parent's own judgement, from the fold alone.

    Of the accepted nodes: those at the level their dependants need, reached on the worker's own
    passed check (V2) or after a verifier (V3); those below it, which no check or verifier brought
    there, so that the parent's acceptance alone settles them (a critical one it does not settle);
    those the user accepted (V4). Then the nodes done outside the map, which no worker of the map
    checked, so that each rests on the parent's word or, at V4, on the user's; the decision nodes
    that stages depend on, with the stages they feed; and the nodes set aside. None while nothing
    is accepted, done or set aside.
    """
    edges = EdgeIndex(workmap) if edges is None else edges
    nodes = list(workmap.nodes.values())
    accepted = [node for node in nodes if node["status"] == "accepted"]
    done = sum(node["status"] == "done" for node in nodes)
    set_aside = sum(node["status"] in SET_ASIDE for node in nodes)
    if not accepted and not done and not set_aside:
        return None
    by_user = sum(node["level"] == "V4" for node in accepted)
    at_level = [node for node in accepted if node["level"] != "V4"
                and LEVELS.index(node["level"]) >= LEVELS.index(required_level(node))]
    verified = sum(node["level"] == "V3" for node in at_level)
    below = len(accepted) - by_user - len(at_level)
    decisions = 0
    fed: set[str] = set()  # each stage once, however many decisions it depends on
    for node in nodes:
        if node["kind"] != "decision":
            continue
        stages = {source for source in edges.sources(node["id"], "depends_on")
                  if workmap.nodes[source]["kind"] == "stage"}
        if stages:
            decisions += 1
            fed |= stages
    return (f"outcome: {len(at_level)} of {len(accepted)} accepted at their needed level "
            f"({len(at_level) - verified} on the worker's check, {verified} verified), {below} below it on the "
            f"parent's judgement, {by_user} accepted by the user (V4); {done} done outside the map; "
            f"{decisions} parent decision nodes feed "
            f"{len(fed)} stages; {set_aside} set aside")


def _line(workmap: WorkMap, node: dict, edges: EdgeIndex, *, summary: bool) -> str:
    marks = f"{word(node['status'])} {node['level']}" + (" stale" if is_stale(workmap, node, edges) else "")
    line = f"[{marks}] {node['id']}: {node['title']}"
    after = edges.targets(node["id"], "depends_on")
    if after:
        line += f" (after {_ids(after)})"
    checked = edges.targets(node["id"], "verifies")
    if checked:
        line += f" (verifies {_ids(checked)})"
    origin = node.get("carried")
    if (origin and origin["status"] not in WAITING and node["status"] in WAITING
            and "contract_revision" not in node["refs"]):
        # A carry replaced the status a worker or an acceptance gave the node where it came from:
        # the line says so until an attempt starts here, since that map may hold its result. A
        # preparation here records its contract, which later status changes keep, so the mark
        # stays off when the parent sets the node back to planned or blocked.
        line += f" (was {origin['status']})"
    if summary and node["summary"]:
        line += f" — {node['summary']}"
    return line


def render_map(workmap: WorkMap, *, budget: int = DEFAULT_BUDGET, since: int | None = None,
               stalls: dict[str, list[str]] | None = None) -> str:
    """The header, the outcome line, one line per node in dependency order, then what is ready
    and what needs the parent.

    The outcome line, like the two lists, covers the whole map, also under ``since``, which is
    held between 0 and the map's revision, where it selects the same nodes. Summaries
    go first when the budget runs short, then the last nodes. The ready and attention lists
    name at most ten nodes each, fewer when the budget leaves no room for them beside the
    header, and count the rest ("and N more"), so the whole text stays within the budget.
    ``stalls`` are the nodes that loop or stall with their reasons (``stalls.signals``): the
    attention list names them too, their reasons come last, under the two lists, and like the
    lists they cover the whole map, also under ``since``.

    Once a node holds usage counters, the whole view, the one without ``since``, gives the map's
    cost line below the outcome line.
    """
    budget = max(MIN_BUDGET, min(budget, MAX_BUDGET))
    if since is not None:
        # Every node changed at a revision from 1 to the map's, so a since outside 0 to that revision
        # selects what the nearer end selects; held there, the header line repeating it stays short.
        since = min(max(since, 0), workmap.revision)
    edges = EdgeIndex(workmap)
    everything = ordered(workmap, edges)
    nodes = everything if since is None else [node for node in everything if node["changed"] > since]
    header = [f"map {workmap.task_id} · revision {workmap.revision}" + (" · closed" if workmap.closed else "")]
    if since is not None:
        header.append(f"changed after revision {since}: {len(nodes)} of {len(everything)} nodes")
    ready = [node["id"] for node in everything if is_ready(workmap, node, edges)]
    attention = [node["id"] for node in everything if needs_attention(node)]
    note = f"… {len(nodes)} {MORE}"  # the longest note on nodes left out
    provenance = outcome(workmap, edges)
    if provenance is not None:
        # Given room at least as long as the lists _footer gives at room 0, it gives lists that fit.
        shortest = len("\n".join(_footer(ready, attention, 0, stalls)))
        if len("\n".join(header + [provenance, note])) + 1 + shortest > budget:
            provenance = OUTCOME_UNFIT
        header.append(provenance)
    # Room for the two lists beside the header and the note.
    room = budget - len("\n".join(header + [note])) - 1
    if since is None:
        # The cost line may take what the two lists leave of that room at their shortest.
        cost = _cost(workmap, room - len("\n".join(_footer(ready, attention, 0, stalls))) - 1)
        header += cost
        room -= sum(len(line) + 1 for line in cost)
    footer = _footer(ready, attention, room, stalls)
    lines: list[str] = []
    for summary in (True, False):
        lines = [_line(workmap, node, edges, summary=summary) for node in nodes]
        text = "\n".join(header + lines + footer)
        if len(text) <= budget:
            return text
    kept: list[str] = []
    for line in lines:
        rest = len(lines) - len(kept) - 1
        note = [f"… {rest} {MORE}"] if rest else []
        if len("\n".join(header + kept + [line] + note + footer)) > budget:
            break
        kept.append(line)
    return "\n".join(header + kept + [f"… {len(lines) - len(kept)} {MORE}"] + footer)


def _cut(text: object, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _escalation(value: object) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{key} {item}" for key, item in value.items())
    return str(value)


def _pins(pins: dict) -> str:
    """Input pins as node=sha256 prefix, so the view says which result each input was."""
    return ", ".join(f"{node}={str(sha)[:12]}" for node, sha in pins.items())


# The usage counters a node record names, in the order it names them (src/transcript_usage.py).
USAGE_LABELS = (("responses", "responses"), ("input_tokens", "input tokens"), ("output_tokens", "output tokens"),
                ("cache_read_input_tokens", "cache read"), ("cache_creation_input_tokens", "cache creation"),
                ("tool_calls", "tool calls"))


# What a node record says once its map's usage records have spent their budget (``usage_spent``).
USAGE_FULL = "usage records: full, so this map keeps no further counters"


def _usage(entry: dict) -> str:
    """One attempt's usage entry on one line: its counters, then the submission they came with."""
    counters = entry["counters"]
    parts = [f"{label} {counters[field]}" for field, label in USAGE_LABELS]
    if counters["model"]:
        parts.append(f"model {counters['model']}")
    if counters["duration_s"] is not None:
        parts.append(f"duration {counters['duration_s']} s")
    verdict = "valid" if entry["valid"] else "invalid"
    if entry["rejection_codes"]:
        verdict += f" (codes {', '.join(entry['rejection_codes'])})"
    return f"usage (attempt {entry['attempt_id']}): {', '.join(parts)} · recorded with a result that was {verdict}"


# What the cost line totals of those counters, under the same names: every count but the responses.
COST_LABELS = tuple((field, label) for field, label in USAGE_LABELS if field != "responses")


def _counted(count: int, plural: str) -> str:
    """A count with its noun, which loses its plural s for one: ``3 tool calls``, ``1 tool call``."""
    return f"{count} {plural[:-1] if count == 1 and plural.endswith('s') else plural}"


def _cost(workmap: WorkMap, room: int) -> list[str]:
    """The map's cost line, cut to ``room`` characters, once a node holds usage counters (#1001); no
    line before that, nor where there is no room at all.

    ``cost: <w> workers (<a> attempts), <n> input tokens, <n> output tokens, <n> cache read, <n> cache
    creation, <n> tool calls, <n> s of worker time · <k> without counters`` totals every attempt that
    holds counters, whatever the submission they were recorded with. A missing count is named and
    never added as zero: the workers are the nodes that hold counters and ``<k>`` the other nodes a
    package was ever prepared for; ``<a> of <m> attempts`` says that those workers ran attempts that
    hold none; and the time covers the attempts that have a duration, then says how many have none.
    """
    counted = {node_id: [entry["counters"] for entry in node["usage"]]
               for node_id, node in workmap.nodes.items() if node.get("usage")}
    if not counted or room < 1:
        return []
    ran = Counter(node_id for node_id, _ in workmap.contracts.values())  # per node, the attempts ever prepared
    usage = [counters for entries in counted.values() for counters in entries]
    # A folded map names the contract of every usage entry, so its workers ran no fewer attempts than these.
    attempts = max(len(usage), sum(ran[node_id] for node_id in counted))
    shown = _counted(attempts, "attempts") if attempts == len(usage) else f"{len(usage)} of {attempts} attempts"
    parts = [f"{_counted(len(counted), 'workers')} ({shown})"]
    parts += [_counted(sum(counters[field] for counters in usage), label) for field, label in COST_LABELS]
    timed = [counters["duration_s"] for counters in usage if counters["duration_s"] is not None]
    if timed:
        untimed = len(usage) - len(timed)
        parts.append(f"{sum(timed)} s of worker time"
                     + (f" ({_counted(untimed, 'attempts')} without a duration)" if untimed else ""))
    without = sum(1 for node_id in ran if node_id not in counted)
    return [_cut("cost: " + ", ".join(parts) + (f" · {without} without counters" if without else ""), room)]


def render_node(workmap: WorkMap, node_id: str) -> str:
    node = workmap.nodes.get(node_id)
    if node is None:
        raise WorkmapError("unknown_node", f"the map has no node {node_id}")
    lines = [f"node {node['id']} ({node['kind']}, risk {node['risk']}, needs {required_level(node)}) "
             f"[{word(node['status'])} {node['level']}]",
             f"title: {node['title']}"]
    if node["summary"]:
        lines.append(f"summary: {node['summary']}")
    if node.get("failure_class"):
        lines.append(f"failure class: {node['failure_class']}")
    if node["reason"]:
        lines.append(f"reason: {node['reason']}")
    if node["ref"]:
        lines.append(f"ref: {node['ref']}")
    origin = node.get("carried")
    if origin:
        lines.append(f"carried from {origin['from']} at revision {origin['revision']}, "
                     f"where it was {origin['status']}")
    relations = [("after", workmap.targets(node_id, "depends_on")),
                 ("needed by", workmap.sources(node_id, "depends_on")),
                 ("verifies", workmap.targets(node_id, "verifies")),
                 ("verified by", workmap.sources(node_id, "verifies")),
                 ("supersedes", workmap.targets(node_id, "supersedes")),
                 ("contradicts", workmap.targets(node_id, "contradicts"))]
    shown = [f"{label} {_ids(ids)}" for label, ids in relations if ids]
    if shown:
        lines.append("; ".join(shown))
    if node["refs"]:
        lines.append(" · ".join(f"{key} {_pins(value) if isinstance(value, dict) else value}"
                                for key, value in node["refs"].items()))
    if node["checks"] is not None:
        checks = node["checks"]
        lines.append(f"checks: passed {checks['passed']}, failed {checks['failed']}, not run "
                     f"{checks['not_run']} · limitations {node['limitations']}")
    if node["findings"]:
        lines.append("findings: " + ", ".join(f"{severity} {count}"
                                              for severity, count in sorted(node["findings"].items())))
    if node["handback"]:
        lines.append(f"hand-back: {node['handback']}")
    if node.get("result_status"):
        lines.append(f"result status: {node['result_status']}")
    if node.get("question"):
        lines.append(f"question: {_cut(node['question'], QUESTION_MAX)}")
    if node.get("escalation"):
        lines.append(f"escalation: {_cut(_escalation(node['escalation']), QUESTION_MAX)}")
    contract = node["refs"].get("contract_revision", "")
    invalid = workmap.invalid.get(contract, 0)
    if invalid:  # in any status: it says why a node went to needs_attention
        codes = list(dict.fromkeys(workmap.invalid_codes.get(contract, [])))
        lines.append(f"invalid submissions: {invalid}" + (f" (codes {', '.join(codes)})" if codes else ""))
    if usage_spent(workmap):  # why a later submission left no counters, before the ones kept
        lines.append(USAGE_FULL)
    # Last, the newest attempt first: when the record runs out of room, the oldest usage goes.
    lines.extend(_usage(entry) for entry in reversed(node.get("usage", ())))
    text = "\n".join(lines)
    return text if len(text) <= NODE_BUDGET else text[:NODE_BUDGET - 1] + "…"


def map_title(workmap: WorkMap) -> str | None:
    """What a map is called beside its task id: its own title, until it has one the title of the first
    goal created, and None for a map with neither, which goes by its task id."""
    return workmap.title or next((node["title"] for node in workmap.nodes.values() if node["kind"] == "goal"), None)


def render_list(maps: list[WorkMap], *, budget: int = DEFAULT_BUDGET, total: int | None = None) -> str:
    """One line per map, the most recently changed first, as many as fit the budget, then how
    many more there are. ``total`` counts the maps the store holds, which may be more than it
    read for this list."""
    if not maps:
        return "no work maps in this workspace"
    lines = []
    for workmap in sorted(maps, key=lambda workmap: (workmap.updated, workmap.task_id), reverse=True):
        counts: dict[str, int] = {}
        for node in workmap.nodes.values():
            counts[word(node["status"])] = counts.get(word(node["status"]), 0) + 1
        tally = ", ".join(f"{status} {count}" for status, count in sorted(counts.items())) or "empty"
        lines.append(f"{workmap.task_id} · revision {workmap.revision}" + (" · closed" if workmap.closed else "")
                     + f" · {map_title(workmap) or 'no title'} · {tally}")
    total = len(lines) if total is None else max(total, len(lines))
    if total == len(lines) and len("\n".join(lines)) <= budget:
        return "\n".join(lines)
    kept: list[str] = []
    for line in lines:
        note = f"… {total - len(kept) - 1} {MORE_MAPS}"
        if len("\n".join(kept + [line, note])) > budget:
            break
        kept.append(line)
    return "\n".join(kept + [f"… {total - len(kept)} {MORE_MAPS}"])

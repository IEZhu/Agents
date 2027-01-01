"""Whether anybody but the user can open a page, by what the client's own server for pages said of it.

A call that puts a new version on a page does not say who can open it. The server's answers do, and the client writes each
of them into its transcript of the session. The gate reads them there, so it keeps nothing about pages itself and nobody
can hand it an answer. Where they do not say it, in the words they were seen to use, the gate asks (docs/human-gate.md).
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
import json
import mmap

from src.decisions import tools
from src.decisions.allowed import open_plain

# The server's tools whose answer says who can open the page it is about.
TELLS = frozenset(f"mcp__{tools.PAGES}__{name}" for name in (
    "edit_version get_artifact publish_files publish_version read_artifact").split())
# What each such answer says of a page that is open to nobody else: whom it is shared with, and whom its folder is.
ALONE = {"read": tools.NOT_SHARED, "folder_audience": tools.NOT_SHARED}
# What only a look at the page says, and no answer to a save: for whom its link does not work.
FAILS, FOR_OTHERS = "link_fails_for", "everyone but the user"
# The two ways in which others can open a page with the reader ``owner``, as the server's guide names them.
OPEN = ("already_open_to_outside_guests", "public_artifact_of_another_organization")
# How old the newest answer can be, and the one that speaks of everybody: the look at the page, or the making of it.
ANSWER_SECONDS = 2 * 3600
LOOK_SECONDS = 12 * 3600
# How far back from its end a transcript is searched, since one session's can grow past a gigabyte.
REACH = 256 * 1024 * 1024


def users_alone(transcript: object, slug: str, version: str, now: float) -> bool:
    """Whether the session's transcript shows that nobody but the user can open the page whose ``version`` a call is about
    to replace. Anything in it that cannot be read or is not as expected shows nothing."""
    try:
        with open_plain(transcript) as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as rows:
            return _alone(rows, slug, version, now)
    except Exception:  # noqa: BLE001 - whatever fails here only has the gate ask
        return False


def _alone(rows: mmap.mmap, slug: str, version: str, now: float) -> bool:
    """The newest answer about the page gave this version, a short while ago. From there back no answer says that somebody
    else can open it, up to one that speaks of everybody and is not too old: a look at the page, or the making of it,
    since the server says that a new page is the user's alone."""
    newest = True
    for at, call, said in _answers(rows, slug):
        if said.get("slug") != slug:  # an answer about another page, which names this one
            continue
        if newest and (said.get("version") != version or now - at > ANSWER_SECONDS):
            return False
        newest = False
        if not 0 <= now - at <= LOOK_SECONDS or any(said.get(field) != word for field, word in ALONE.items()) or any(
                said.get(field) for field in OPEN):
            return False
        if FAILS in said:
            return said[FAILS] == FOR_OTHERS
        if "slug" not in call["input"]:
            return True
    return False


def _answers(rows: mmap.mmap, slug: str) -> Iterator[tuple[float, dict, dict]]:
    """The server's answers that name the page, the newest first: when each came, the call it answers and what it says.
    A call that failed changed nothing and is left out."""
    floor = max(0, len(rows) - REACH)
    for start, row, result in _blocks(rows, slug, "tool_result", floor, len(rows)):
        if result.get("is_error"):
            continue
        call = next((block for _, _, block in _blocks(rows, f'"{result["tool_use_id"]}"', "tool_use", floor, start)
                     if block["id"] == result["tool_use_id"]), None)
        if call is not None and call["name"] in TELLS:
            # The server's own answer stands first; a page's content or a word to the agent can follow it.
            said = result["content"] if isinstance(result["content"], str) else result["content"][0]["text"]
            yield moment(row["timestamp"]), call, json.loads(said)


def _blocks(rows: mmap.mmap, needle: str, kind: str, floor: int, end: int) -> Iterator[tuple[int, dict, dict]]:
    """The blocks of one kind in the rows that hold the needle, from the last row that ends before ``end`` back: where the
    row begins, the row and the block. A row without its end is still being written, and only the rows of the conversation
    count, not the client's other copies of a message."""
    while (at := rows.rfind(needle.encode(), floor, end)) >= 0:
        end, stop = rows.rfind(b"\n", 0, at) + 1, rows.find(b"\n", at)
        if stop < 0 or rows.find(f'"{kind}"'.encode(), end, stop) < 0:
            continue
        row = json.loads(rows[end:stop])
        if row.get("type") in ("assistant", "user") and isinstance(row["message"]["content"], list):
            yield from ((end, row, block) for block in row["message"]["content"] if block["type"] == kind)


def moment(stamp: object) -> float | None:
    """When a row of the client's transcript was written; None when it does not say so."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None

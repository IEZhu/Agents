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
from src.decisions.tools import PAGE_ID

# The server's tools that only look at a page, with the fields of such a call; one that names a file of the page is answered
# with what stands in the file, which others may have written.
LOOKS = {f"mcp__{tools.PAGES}__{name}": frozenset(fields.split()) for name, fields in (
    ("get_artifact", "slug"), ("read_artifact", "limit offset slug"))}
# And those that save a version of it. Their answers say, too, who can open the page.
SAVES = frozenset({f"mcp__{tools.PAGES}__edit_version", *tools.NEW_PAGE})
# What each such answer says of a page that is open to nobody else: whom it is shared with, and whom its folder is.
ALONE = {"read": tools.NOT_SHARED, "folder_audience": tools.NOT_SHARED}
# What only a look at the page says, and no answer to a save: for whom its link does not work.
FAILS, FOR_OTHERS = "link_fails_for", "everyone but the user"
# Every other field the answers about pages of one user were seen to have. The server names guests and the like in fields
# of their own, so an answer with one that is not known here may say that somebody else can open the page.
KNOWN = frozenset((
    "appliedOver authorship_notice contract favicon files history icon local_copy made_from_type minContract next_offset "
    "notice offset own_file_count owned_by_user part preferredContract seq slug title total_lines type_note updated_at url "
    "version version_note wake").split()) | ALONE.keys() | {FAILS}
WAKE = frozenset({"reason", "state"})
# How old the newest answer can be, and the one that speaks of everybody: the look at the page, or the making of it.
ANSWER_SECONDS = 2 * 3600
LOOK_SECONDS = 12 * 3600
# How far back from its end a transcript is searched, since one session's can grow past a gigabyte.
REACH = 256 * 1024 * 1024


def users_alone(event: dict, slug: str, version: str, now: float) -> bool:
    """Whether the session's transcript shows that nobody but the user can open the page whose ``version`` the event's call
    is about to replace. Anything in it that cannot be read or is not as expected shows nothing, and neither does it for a
    call of a subagent, whose own calls the client writes into another file."""
    if event.get("agent_id"):
        return False
    try:
        with open_plain(event.get("transcript_path")) as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as rows:
            return _alone(rows, slug, version, event.get("tool_use_id"), now)
    except Exception:  # noqa: BLE001 - whatever fails here only has the gate ask
        return False


def refused(event: dict, slug: object) -> bool:
    """Whether the newest save of the page that has an answer failed, by the same transcript: one that the human refused is
    such a save. So their No to one of the tools that save a page holds for the others, until they let a save pass."""
    if not isinstance(slug, str) or PAGE_ID.fullmatch(slug) is None:
        return False
    try:
        with open_plain(event.get("transcript_path")) as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as rows:
            for _, stop, call in _blocks(rows, slug, max(0, len(rows) - REACH), len(rows)):
                if call["type"] == "tool_use" and call["id"] != event.get("tool_use_id") and call["name"] in SAVES and _names(
                        call, slug):
                    _, result = _result(rows, call, stop)
                    if result is not None:
                        return bool(result.get("is_error"))
    except Exception:  # noqa: BLE001 - where no such save is seen, a change of a page stays what it is
        return False
    return False


def _alone(rows: mmap.mmap, slug: str, version: str, asking: object, now: float) -> bool:
    """The newest answer about the page gave this version, a short while ago. From there back no answer says that somebody
    else can open it, up to one that speaks of everybody and is not too old: a look at the page, or the making of it,
    since the server says that a new page is the user's alone. And no save of the page failed since the last one that did
    not: one that the human refused is such a save, and a look does not take their No back."""
    newest, shown, saved = True, False, False
    for call, at, said in _calls(rows, slug, asking):
        look = call["name"] in LOOKS
        if said is None:
            if not (shown if look else saved):
                return False
            continue
        saved = saved or not look
        if not shown:
            if newest and (said["version"] != version or now - at > ANSWER_SECONDS):
                return False
            newest = False
            if not 0 <= now - at <= LOOK_SECONDS or not _users(said):
                return False
            made = call["name"] in tools.NEW_PAGE and "slug" not in call["input"]
            if look and said[FAILS] != FOR_OTHERS or made and not _private(call["input"]):
                return False
            shown = look or made
        if shown and saved:
            return True
    return shown


def _users(said: dict) -> bool:
    """Whether an answer says ``owner`` of the page and of its folder, and nothing that is not known."""
    return (all(said.get(field) == word for field, word in ALONE.items()) and said.keys() <= KNOWN
            and said.get("owned_by_user", True) is True and said.get("wake", {}).keys() <= WAKE)


def _private(made: dict) -> bool:
    """Whether the call that made the page named nobody, and nothing that is not known."""
    return made.keys() <= tools.NEW_PAGE_FIELDS | set(tools.NEW_PAGE.values()) and not tools.names_readers(made)


def _calls(rows: mmap.mmap, slug: str, asking: object) -> Iterator[tuple[dict, float | None, dict | None]]:
    """The calls of the server that were about the page, the newest first: each with when its answer came and what it says.
    Both are None for a call that failed, for one whose answer is not there, is in other words or is about another page,
    and for a look in a form that is not known. Only the call the gate is asked about (``asking``) is left out."""
    floor = max(0, len(rows) - REACH)
    if rows.find(slug.encode(), rows.rfind(b"\n", floor) + 1) >= 0:
        raise ValueError("the row about the page is still being written")
    for start, stop, block in _blocks(rows, slug, floor, len(rows)):
        if block["type"] == "tool_use":
            call = block
            if call["id"] == asking or not _names(call, slug):
                continue
        elif block["type"] == "tool_result":
            call = next((made for _, _, made in _blocks(rows, f'"{block["tool_use_id"]}"', floor, start)
                         if made["type"] == "tool_use" and made["id"] == block["tool_use_id"]), None)
            if call is None:
                raise ValueError("an answer without its call")
            stop = start
            # A call that names the page stands in a row of its own, and one that made it or has its link could not.
            if _names(call, slug) or call["name"] not in LOOKS.keys() | SAVES or _answer(rows, call, slug, stop)[1] is None:
                continue
        else:
            continue
        known = call["input"].keys() <= LOOKS.get(call["name"], call["input"].keys())
        yield call, *(_answer(rows, call, slug, stop) if known else (None, None))


def _names(call: dict, slug: str) -> bool:
    """Whether it is a call about pages that names this one."""
    return call["name"] in LOOKS.keys() | SAVES and slug in json.dumps(call["input"])


def _answer(rows: mmap.mmap, call: dict, slug: str, start: int) -> tuple[float | None, dict | None]:
    """When the server answered a call, and what it said of the page."""
    at, result = _result(rows, call, start)
    if result is None or result.get("is_error"):
        return None, None
    # The server's own answer stands first; a page's content or a word to the agent can follow it.
    text = result["content"] if isinstance(result["content"], str) else result["content"][0]["text"]
    try:
        said = json.loads(text)
    except ValueError:
        return None, None
    return (at, said) if isinstance(said, dict) and said.get("slug") == slug else (None, None)


def _result(rows: mmap.mmap, call: dict, start: int) -> tuple[float | None, dict | None]:
    """The result of a call and when it was written, from the rows after ``start``; None for one that is not there."""
    needle = f'"{call["id"]}"'.encode()
    while (at := rows.find(needle, start)) >= 0:
        begin, start = rows.rfind(b"\n", 0, at) + 1, rows.find(b"\n", at)
        row = json.loads(rows[begin:start])
        content = row["message"]["content"] if row.get("type") == "user" else ()
        for block in content if isinstance(content, list) else ():
            if block.get("tool_use_id") == call["id"]:
                return moment(row.get("timestamp")), block
    return None, None


def _blocks(rows: mmap.mmap, needle: str, floor: int, end: int) -> Iterator[tuple[int, int, dict]]:
    """The blocks of the rows that hold the needle, from the last row that ends before ``end`` back, with where the row
    begins and ends. Only the rows of the conversation count, not the client's other copies of a message."""
    while (at := rows.rfind(needle.encode(), floor, end)) >= 0:
        end, stop = rows.rfind(b"\n", 0, at) + 1, rows.find(b"\n", at)
        if rows.find(b'"tool_', end, stop) < 0:
            continue
        row = json.loads(rows[end:stop])
        if row.get("type") in ("assistant", "user") and isinstance(row["message"]["content"], list):
            yield from ((end, stop, block) for block in reversed(row["message"]["content"]))


def moment(stamp: object) -> float | None:
    """When a row of the client's transcript was written; None when it does not say so."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None

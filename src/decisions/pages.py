"""Whether anybody but the user can open a page, and whether the user refused the last change of it, by what the client wrote
of the calls to its own server for pages.

A call that puts a new version on a page does not say who can open it. The server's answers do, and the client writes each
of them into its transcript of the session, as it does a call that the user refused. The gate reads them there, so it keeps
nothing about pages itself and nobody can hand it an answer. Where they do not say it, in the words they were seen to use,
the gate asks (docs/human-gate.md).
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import tee
import json
import math
import mmap
from pathlib import Path

from src.decisions import tools
from src.decisions.allowed import open_plain

# The server's tools that only look at a page, with the fields of such a call; one that names a file of the page is answered
# with what stands in the file, which others may have written.
LOOKS = {f"mcp__{tools.PAGES}__{name}": frozenset(fields.split()) for name, fields in (
    ("get_artifact", "slug"), ("read_artifact", "limit offset slug"))}
# Those that save a version of it, whose answers say, too, who can open the page; and every one that changes a page.
SAVES = frozenset({f"mcp__{tools.PAGES}__edit_version", *tools.NEW_PAGE})
CHANGES = tools.CHANGES_PAGE | tools.NEW_PAGE.keys()
# What each such answer says of a page that is open to nobody else: whom it is shared with, and whom its folder is.
ALONE = {"read": tools.NOT_SHARED, "folder_audience": tools.NOT_SHARED}
# What only a look at the page says, and no answer to a save: for whom its link does not work.
FAILS, FOR_OTHERS = "link_fails_for", "everyone but the user"
# Every other field the answers about pages of one user were seen to have, but for the notice that somebody else wrote on
# the page. The server names guests and the like in fields of their own, so an answer with one that is not known here may
# say that somebody else can open the page.
KNOWN = frozenset((
    "appliedOver contract favicon files history icon local_copy made_from_type minContract next_offset notice offset "
    "own_file_count owned_by_user part preferredContract seq slug title total_lines type_note updated_at url version "
    "version_note wake").split()) | ALONE.keys() | {FAILS}
WAKE = frozenset({"reason", "state"})
# How old the newest answer can be, and the one that speaks of everybody: the look at the page, or the making of it.
ANSWER_SECONDS = 2 * 3600
LOOK_SECONDS = 12 * 3600
# How much of the transcripts is searched, the newest first, since those of one session can grow past a gigabyte; and what
# stands in the list of calls where the search ended.
REACH = 512 * 1024 * 1024
UNREAD = "unread"
# What stands there before a file is opened: no call that follows is newer than its time.
EARLIER = "earlier"
# How much later than its file says a row can have been written: some file systems keep whole seconds.
COARSE_SECONDS = 2


@dataclass(frozen=True)
class Call:
    """A call of the server's tools, as the transcript shows it."""
    name: str
    input: dict
    at: float = math.inf  # when its answer was written, and for a call without one when the call was
    sent: float = -math.inf  # when the call was written
    answered: bool = False
    failed: bool = False
    said: dict | None = None  # the server's answer, where it is in its usual form

    @property
    def page(self) -> str | None:
        """The id of the page that the call names, also inside its link; None where it names none, or in another way."""
        return page_id(self.input.get("slug"))

    @property
    def made(self) -> bool:
        """Whether it is the call that makes a page, and so cannot name it."""
        return self.name in tools.NEW_PAGE and "slug" not in self.input


def page_id(slug: object) -> str | None:
    """The one page id in what a call gives as its page."""
    found = set(tools.PAGE_ID.findall(slug.lower())) if isinstance(slug, str) else ()
    return found.pop() if len(found) == 1 else None


def users_alone(event: dict, slug: str, version: str, now: float) -> bool:
    """Whether the session's transcripts show that nobody but the user can open the page whose ``version`` the event's call
    is about to replace, and no refusal of a change of it that still stands. Anything in them that is not as expected shows
    nothing, and neither do they for a call of a subagent, which can lie between the calls that they order by time."""
    if event.get("agent_id"):
        return False
    try:
        changes, answers = tee(_calls(event))
        return not _refused(changes, slug) and _alone(answers, slug, version, now)
    except Exception:  # noqa: BLE001 - whatever fails here only has the gate ask
        return False


def refused(event: dict, slug: object) -> bool:
    """Whether the user refused a change of the page and has let no change pass that was sent after the refusal, whichever
    tool changes it. One sent before it may have been let through before it, or beside it, and speaks of no change of mind.
    Any change that failed counts as refused, since the two cannot be told apart for certain."""
    try:
        return _refused(_calls(event), page_id(slug))
    except Exception:  # noqa: BLE001 - where there is no transcript, a change of a page stays what it is
        return False


def _refused(calls: Iterator[Call], page: str | None) -> bool:
    """For a page that is not named by its id, a refusal of any page counts, and for each page one of a page that is not.
    Where no change passed up to the point at which the search ended, there may be a refusal before."""
    passed = {}  # for each page when the last change was sent that the user let pass
    for call in calls:
        if page is not None and call.at < passed.get(page, -math.inf):
            return False  # so is everything that follows
        if call.name == UNREAD:
            return True
        if call.name not in CHANGES or call.made or not call.answered or page and call.page not in (None, page):
            continue
        if call.failed:
            if not call.at < passed.get(call.page, -math.inf):
                return True
        elif call.page is not None:
            passed[call.page] = max(call.sent, passed.get(call.page, -math.inf))
    return False


def _alone(calls: Iterator[Call], page: str, version: str, now: float) -> bool:
    """The newest answer about the page gave this version, a short while ago. From there back no answer says that somebody
    else can open it, up to one that speaks of everybody and is not too old: a look at the page, or the making of it,
    since the server says that a new page is the user's alone."""
    newest = True
    for call in calls:
        if call.name == UNREAD:
            return False
        if call.name not in LOOKS.keys() | SAVES or call.failed or call.page not in (None, page):
            continue
        about = page_id((call.said or {}).get("slug"))
        if call.page is None and about not in (None, page) or call.made and about is None:
            continue  # it is about another page
        look, said = call.name in LOOKS, call.said
        if look and not call.input.keys() <= LOOKS[call.name] or said is None or said.get("slug") != page:
            return False
        if newest and (said["version"] != version or now - call.at > ANSWER_SECONDS):
            return False
        newest = False
        if not 0 <= now - call.at <= LOOK_SECONDS or not _users(said):
            return False
        if look:
            return said[FAILS] == FOR_OTHERS
        if call.made:
            return _private(call.input)
    return False


def _users(said: dict) -> bool:
    """Whether an answer says ``owner`` of the page and of its folder, and nothing that is not known."""
    return (all(said.get(field) == word for field, word in ALONE.items()) and said.keys() <= KNOWN
            and said.get("owned_by_user", True) is True and said.get("wake", {}).keys() <= WAKE)


def _private(made: dict) -> bool:
    """Whether the call that made the page named nobody, and nothing that is not known."""
    return made.keys() <= tools.NEW_PAGE_FIELDS | set(tools.NEW_PAGE.values()) and not tools.names_readers(made)


def _calls(event: dict) -> Iterator[Call]:
    """The calls of the server's tools in the session and in its subagents, the newest first, without the one that the gate
    is asked about. The client writes a subagent's calls into a file of its own, in a folder beside the session's. A file
    is read only once no newer call can stand in the others, since most questions end at a recent call."""
    named = Path(event["transcript_path"])
    above = (folder.parent for folder in named.parents if folder.name == "subagents")
    own = next(above, named.parent) if named.name.startswith("agent-") else named.with_suffix("")
    files, found, left = {named: named.stat()}, [], REACH
    for path in (own.with_name(f"{own.name}.jsonl"), *(own / "subagents").rglob("agent-*.jsonl")):
        try:
            files[path] = path.stat()
        except OSError:  # not there
            continue
    for path, file in sorted(files.items(), key=lambda item: -item[1].st_mtime):
        while found and found[0].at > file.st_mtime + COARSE_SECONDS:
            yield found.pop(0)
        yield Call(EARLIER, {}, file.st_mtime + COARSE_SECONDS)
        try:
            with open_plain(str(path)) as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as rows:
                # The part that is left of the search, from the first whole row in it; none of a file where nothing is left.
                start = rows.find(b"\n", len(rows) - left) + 1 or len(rows) if len(rows) > left else 0
                left -= len(rows)
                read = list(_rows(rows, start, event.get("tool_use_id")))[::-1]
        except (OSError, ValueError):
            read = [Call(UNREAD, {})] if file.st_size else []
        found = sorted((*read, *found), key=lambda call: -call.at)
    yield from found


def _rows(rows: mmap.mmap, start: int, asking: object) -> Iterator[Call]:
    """The calls of one transcript in the order of its rows from ``start``, each with its answer. A row that names the
    server and is no row of the client's, or not yet a whole one, stands as a call of which nothing is known, in its place
    among the others."""
    needle, end = f'"mcp__{tools.PAGES}__'.encode(), rows.rfind(b"\n") + 1
    if start:
        yield Call(UNREAD, {}, _since(rows, start, end))
    while (at := rows.find(needle, start, end)) >= 0:
        begin, start = rows.rfind(b"\n", 0, at) + 1, rows.find(b"\n", at)
        try:
            row = json.loads(rows[begin:start])
            content = row["message"]["content"] if row.get("type") == "assistant" else ()
            made = [(block["name"], dict(block["input"]), str(block["id"])) for block in content
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                    and block["name"].startswith(needle[1:].decode()) and block["id"] != asking]
        except (ValueError, KeyError, TypeError, AttributeError):
            yield Call(min(SAVES), {}, _since(rows, start + 1, end))
            continue
        for name, value, call in made:
            sent = moment(row.get("timestamp"))
            yield Call(name, value, **{"at": math.inf if sent is None else sent, **_answer(rows, call, start, end)},
                       sent=-math.inf if sent is None else sent)
    if rows.find(needle, end) >= 0 and not (asking and rows.find(f'"{asking}"'.encode(), end) >= 0):
        yield Call(min(SAVES), {})


def _since(rows: mmap.mmap, start: int, end: int) -> float:
    """When the first row after ``start`` that says it was written."""
    while 0 < (stop := rows.find(b"\n", start, end)):
        try:
            if (at := moment(json.loads(rows[start:stop]).get("timestamp"))) is not None:
                return at
        except (ValueError, AttributeError):
            pass
        start = stop + 1
    return math.inf


def _answer(rows: mmap.mmap, call: str, start: int, end: int) -> dict:
    """The answer to a call from the rows after ``start``, as the fields of a ``Call``; none of them for one without it."""
    needle = f'"{call}"'.encode()
    while (at := rows.find(needle, start, end)) >= 0:
        begin, start = rows.rfind(b"\n", 0, at) + 1, rows.find(b"\n", at)
        try:
            row = json.loads(rows[begin:start])
            content = row["message"]["content"] if row.get("type") == "user" else ()
            result = next(block for block in content if block.get("tool_use_id") == call)
        except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
            continue
        # The server's own answer stands first; a page's content or a word to the agent can follow it.
        text, said = result.get("content"), None
        try:
            said = json.loads(text if isinstance(text, str) else text[0]["text"])
        except (ValueError, LookupError, TypeError):
            pass
        at = moment(row.get("timestamp"))
        return {"at": math.inf if at is None else at, "answered": True, "failed": bool(result.get("is_error")),
                "said": said if isinstance(said, dict) else None}
    return {}


def moment(stamp: object) -> float | None:
    """When a row of the client's transcript was written; None when it does not say so."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None

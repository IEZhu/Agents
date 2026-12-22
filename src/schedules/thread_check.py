"""The thread check before a review completes (#987): which review threads block, and why.

flows/pr-review.md runs it in step 5 and before both completion statuses of its autodev mode
(items 8 and 10). One rule decides it for both callers: `scripts/dev/pr_threads.py
--check-complete` in an interactive session, and the broker's ``gh.check_complete``
(`src.schedules.broker`) in a runner session.

A thread blocks while it is unresolved, and while a comment in it waits for an answer: a comment
that is not ours, with no comment of ours after it in the thread, and that the caller does not
count as answered elsewhere (``handled``: a runner session answers in a pull request comment,
since it cannot reply in a thread). A thread the owner said does not block is exempt; it is named
by its first comment, whose database ID is the one in the thread's ``#discussion_r<ID>`` link.

Who "we" are, and which threads and comments count, is the caller's to say: the helper passes
every thread with its first and last comment, the broker only the threads a runner session may
resolve, with the comments it has to answer (design 5.2). In autodev mode both tell the agent's
comments by one rule, `marked`. Nothing here reads GitHub, so a caller that cannot list the
threads whole fails the check itself. Only the standard library is imported: the helper needs
nothing but ``gh`` and this checkout.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Collection, Iterable, Mapping

MARKER = "<!-- autodev -->"  # the first line of every self-development comment (design 5.5)

Ours = Callable[[Mapping], bool]


def marked(body: object) -> bool:
    """Whether a comment body starts with the agent marker line: the marker alone, or followed by a
    line break, LF or CRLF."""
    return isinstance(body, str) and (body == MARKER or body.startswith((MARKER + "\n", MARKER + "\r\n")))


@dataclass(frozen=True)
class Verdict:
    """One thread and why it blocks (or, for an exempt thread, would block)."""
    thread: str | None  # the thread's node ID
    path: str | None
    line: int | None
    comment: int | None  # the database ID of the thread's first comment
    reason: str


@dataclass(frozen=True)
class Decision:
    blocking: tuple[Verdict, ...]
    exempt: tuple[Verdict, ...]

    @property
    def passed(self) -> bool:
        return not self.blocking


def first_comment(thread: Mapping) -> int | None:
    """The database ID of the thread's first comment, which names the thread."""
    comments = thread.get("comments") or []
    return comments[0].get("databaseId") if comments else None


def waiting(comments: Iterable[Mapping], ours: Ours, handled: Collection[int] = ()) -> list[Mapping]:
    """The comments still waiting for an answer, oldest first. An answer of ours in the thread answers
    every comment before it; a handled comment was answered elsewhere."""
    left: list[Mapping] = []
    for comment in comments:
        if ours(comment):
            left.clear()
        elif comment.get("databaseId") not in handled:
            left.append(comment)
    return left


def reason(thread: Mapping, ours: Ours, handled: Collection[int] = ()) -> str | None:
    """Why the thread blocks, or None when it does not."""
    comments = list(thread.get("comments") or [])
    if not comments:
        return "its comments could not be read"
    left = waiting(comments, ours, handled)
    if not thread.get("isResolved"):
        return "unresolved, " + (f"and {_name(left[-1])} waits for an answer" if left else "answered")
    if left:
        return f"resolved, but {_name(left[-1])} waits for an answer"
    return None


def decide(threads: Iterable[Mapping], ours: Ours, *, handled: Collection[int] = (),
           exempt: Collection[int] = ()) -> Decision:
    """The check over ``threads``, each ``{"id", "isResolved", "path", "line", "comments"}`` with its
    comments oldest first, each comment ``{"databaseId", "author": {"login"}, "body"}``. ``ours``
    tells our comments; ``exempt`` holds the first comments of threads the owner said do not block."""
    blocking, exempted = [], []
    for thread in threads:
        why, first = reason(thread, ours, handled), first_comment(thread)
        if first is not None and first in exempt:
            exempted.append(_verdict(thread, first, why or "it would not block"))
        elif why:
            blocking.append(_verdict(thread, first, why))
    return Decision(tuple(blocking), tuple(exempted))


def _verdict(thread: Mapping, first: int | None, why: str) -> Verdict:
    return Verdict(thread.get("id"), thread.get("path"), thread.get("line"), first, why)


def _name(comment: Mapping) -> str:
    """GitHub returns a null author for a deleted account."""
    author = comment.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    return f"c{comment.get('databaseId')} by {login or 'ghost'}"

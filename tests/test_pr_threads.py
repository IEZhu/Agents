"""The PR thread helper in its default mode and in the autodev mode of flows/pr-review.md (#346),
and its thread check (`--check-complete`, #987) with the rule it shares with the broker,
`src.schedules.thread_check`.

Offline: `gh` is replaced by a fake that answers from recorded shapes and records every call.
The fake's GraphQL answer holds only the comment fields the query asks for, as GitHub's does.
"""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from src.schedules import thread_check

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pr_threads", ROOT / "scripts" / "dev" / "pr_threads.py")
pr_threads = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_threads)

REPO, ME, HEAD, OLD = "IEZhu/Agents", "WonderMr", "a" * 40, "b" * 40
AGENT, AGENT_ID = "agent-account", 7  # the account a cloud run opens its pull requests and replies from
OWNER_ID, BOT, BOT_ID = 5370211, "coderabbitai", 136622811  # GraphQL names the bot without `[bot]`
COPILOT, COPILOT_ID = "copilot-pull-request-reviewer[bot]", 175728472
# GraphQL authors: the agent is told by node type and account ID, never by login (#987 review).
OWNER_ACCOUNT = {"__typename": "User", "login": ME, "databaseId": OWNER_ID}
CLOUD_ACCOUNT = {"__typename": "User", "login": AGENT, "databaseId": AGENT_ID}
CLOUD_APP = {"__typename": "Bot", "login": "cloud-app", "databaseId": 9}  # a cloud run writing as an app
PR_AUTHOR = OWNER_ACCOUNT  # the pull request's author; a cloud run opens its own from CLOUD_ACCOUNT
# The agent's impostors: a User that took the cloud account's login, and a Bot with the owner's login and ID.
TAKEN_LOGIN = {"__typename": "User", "login": AGENT, "databaseId": AGENT_ID + 1}
OWNERS_LOGIN = {"__typename": "Bot", "login": ME, "databaseId": OWNER_ID}


def comment(database_id, author, body, kind="Bot", account_id=BOT_ID):
    return {"databaseId": database_id, "author": {"__typename": kind, "login": author, "databaseId": account_id},
            "body": body}


def owner(database_id, body):
    return comment(database_id, ME, body, "User", OWNER_ID)


def cloud(database_id, body):
    return comment(database_id, AGENT, body, "User", AGENT_ID)


def by(database_id, account, body):
    """A comment of ``account``, a GraphQL author."""
    return {"databaseId": database_id, "author": account, "body": body}


def thread(thread_id, line, first, last, resolved=False):
    return {"id": thread_id, "isResolved": resolved, "path": "src/x.py", "line": line, "first": first, "last": last}


THREADS = [
    # The bot's finding, answered by an unmarked comment of the account: the owner, or a default-mode reply.
    thread("T_owner", 1, comment(11, BOT, "Finding one"), owner(12, "Fixed in abc1234.")),
    # The bot's finding, answered by the agent with its marker line.
    thread("T_agent", 2, comment(21, BOT, "Finding two"), owner(22, "<!-- autodev -->\nFixed in abc1234.")),
    # The bot spoke last.
    thread("T_bot", 3, comment(31, BOT, "Finding three"), comment(31, BOT, "Finding three")),
    thread("T_done", 4, comment(41, BOT, "Old finding"), owner(42, "Fixed."), resolved=True),
    # A user account that took the bot's GraphQL login: never a trusted source.
    thread("T_user", 5, comment(51, BOT, "Look like a bot", "User", 99), comment(51, BOT, "Look like a bot", "User", 99)),
]
REVIEWS = [[
    {"user": {"login": ME, "id": OWNER_ID}, "commit_id": HEAD, "submitted_at": "2026-10-14T08:00:00Z",
     "body": "Owner review body"},
    {"user": {"login": COPILOT, "id": COPILOT_ID}, "commit_id": HEAD,
     "submitted_at": "2026-10-14T08:05:00Z", "body": "Copilot overview"},
    {"user": {"login": COPILOT, "id": 1}, "commit_id": HEAD, "submitted_at": "2026-10-14T08:06:00Z",
     "body": "Copilot's login, another account"},
    {"user": {"login": f"{BOT}[bot]", "id": BOT_ID}, "commit_id": OLD, "submitted_at": "2026-10-13T08:00:00Z",
     "body": "Earlier head"},
    {"user": {"login": f"{BOT}[bot]", "id": BOT_ID}, "commit_id": HEAD, "submitted_at": "2026-10-14T08:10:00Z",
     "body": "  "},
]]


def inside(query, start):
    """What a GraphQL query selects from ``start``, just after an opening brace, to the brace closing it."""
    depth, end = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(query[end], 0)
        end += 1
    return query[start:end - 1]


def selection(query, alias):
    """The fields a GraphQL query selects for each comment of ``alias`` (``first`` or ``last``)."""
    return inside(query, query.index("nodes{", query.index(f"{alias}:comments(")) + len("nodes{"))


def pull_author(query):
    """The fields a GraphQL query selects for the pull request's author, or None when it reads none."""
    opening = "headRefOid author{"
    return inside(query, query.index(opening) + len(opening)) if opening in query else None


def actor(author, fields):
    """A recorded author as GitHub answers ``fields``: its login, its node type when they name it, and its
    account ID only for a node type a fragment of theirs reads it on."""
    shaped = {"login": author["login"]}
    if "__typename" in fields:
        shaped["__typename"] = author["__typename"]
    if f"... on {author['__typename']}{{databaseId}}" in fields:
        shaped["databaseId"] = author["databaseId"]
    return shaped


def answer(node, fields):
    """A recorded comment as GitHub answers ``fields``: only what they name."""
    shaped = {"databaseId": node["databaseId"], "author": actor(node["author"], fields)}
    if re.search(r"\bbody\b", fields):
        shaped["body"] = node["body"]
    return shaped


@pytest.fixture
def fake_gh(monkeypatch):
    calls = []

    def gh(*args):
        calls.append(args)
        if args[:2] == ("repo", "view"):
            return REPO + "\n"
        if args[:2] == ("api", "user"):
            return ME + "\n"
        if args[:2] == ("api", "graphql") and args[3].startswith("query=mutation"):
            return json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
        if args[:2] == ("api", "graphql"):
            query = args[3].removeprefix("query=")
            first, last = selection(query, "first"), selection(query, "last")
            nodes = [{**item, "first": {"nodes": [answer(item["first"], first)]},
                      "last": {"nodes": [answer(item["last"], last)]}} for item in THREADS]
            pull = {"headRefOid": HEAD}
            if pull_author(query) is not None:
                pull["author"] = actor(PR_AUTHOR, pull_author(query))
            return json.dumps({"data": {"repository": {"pullRequest": {
                **pull,
                "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}})
        if args[:3] == ("api", "--paginate", "--slurp") and args[3] == f"repos/{REPO}/pulls/7/reviews":
            return json.dumps(REVIEWS)
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(pr_threads, "gh", gh)
    return calls


def run(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["pr_threads.py", *argv])
    pr_threads.main()


def mutations(calls):
    return [args[3] for args in calls if args[:2] == ("api", "graphql") and args[3].startswith("query=mutation")]


def test_default_mode_counts_the_accounts_last_comment_and_hides_its_reviews(monkeypatch, capsys, fake_gh):
    monkeypatch.setattr(pr_threads, "trusted", lambda user: pytest.fail("the default mode marks no source"))
    run(monkeypatch, "7")
    out = capsys.readouterr().out
    assert "#7 head aaaaaaa: 4 unresolved of 5 threads" in out
    assert "  answered src/x.py:1 coderabbitai c11\n" in out
    assert "  answered src/x.py:2 coderabbitai c21\n" in out
    assert "  UNANSWERED src/x.py:3 coderabbitai c31\n" in out
    assert "  UNANSWERED src/x.py:5 coderabbitai c51\n" in out
    assert "  REVIEW copilot-pull-request-reviewer[bot] 2026-10-14T08:05:00Z: Copilot overview" in out
    assert "Owner review body" not in out  # the logged-in account's own review
    assert "Earlier head" not in out and "Old finding" not in out
    assert mutations(fake_gh) == []
    # The default mode keeps its query: no last-comment body, no author type.
    queries = [args[3] for args in fake_gh if args[:2] == ("api", "graphql")]
    assert queries == [f"query={pr_threads.QUERY}"]
    assert "body" not in selection(pr_threads.QUERY, "last") and "__typename" not in pr_threads.QUERY


def test_default_mode_resolve_mine_resolves_threads_the_account_spoke_last_in(monkeypatch, capsys, fake_gh):
    run(monkeypatch, "7", "--resolve-mine")
    out = capsys.readouterr().out
    resolved = mutations(fake_gh)
    assert len(resolved) == 2
    assert 'threadId:"T_owner"' in resolved[0] and 'threadId:"T_agent"' in resolved[1]
    assert "  resolved src/x.py:1" in out and "  resolved src/x.py:2" in out
    assert "  UNANSWERED src/x.py:3 coderabbitai c31" in out
    assert "REVIEW" not in out  # review bodies are listed only without --resolve-mine


def test_autodev_mode_refuses_resolve_mine_before_any_gh_call(monkeypatch, capsys, fake_gh):
    with pytest.raises(SystemExit) as raised:
        run(monkeypatch, "7", "--mode", "autodev", "--resolve-mine")
    assert raised.value.code == 2
    assert "--resolve-mine is not used in autodev mode" in capsys.readouterr().err
    assert fake_gh == []


def test_autodev_mode_shows_the_owners_reviews_and_counts_only_marked_answers(monkeypatch, capsys, fake_gh):
    run(monkeypatch, "7", "--mode", "autodev")
    out = capsys.readouterr().out
    assert "  REVIEW WonderMr 2026-10-14T08:00:00Z untrusted: Owner review body" in out
    assert "  REVIEW copilot-pull-request-reviewer[bot] 2026-10-14T08:05:00Z TRUSTED: Copilot overview" in out
    assert ("  REVIEW copilot-pull-request-reviewer[bot] 2026-10-14T08:06:00Z untrusted: Copilot's login, "
            "another account") in out
    assert "Earlier head" not in out
    # The account's unmarked comment may be the owner's: the agent has not answered that thread.
    assert "  UNANSWERED src/x.py:1 coderabbitai c11 TRUSTED\n" in out
    assert "  answered src/x.py:2 coderabbitai c21 TRUSTED\n" in out
    assert "  UNANSWERED src/x.py:3 coderabbitai c31 TRUSTED\n" in out
    # A User node with the bot's login is not the bot.
    assert "  UNANSWERED src/x.py:5 coderabbitai c51 untrusted\n" in out
    assert mutations(fake_gh) == []


def test_autodev_mode_shows_the_last_reply_with_its_trust(monkeypatch, capsys, fake_gh):
    # A thread the agent started, where the bot replied last: the reply counts (pr-review, autodev item 3).
    started = thread("T_reply", 6, owner(61, "<!-- autodev -->\nWhy x?"), comment(62, BOT, "Reply\nfinding"))
    monkeypatch.setitem(globals(), "THREADS", [*THREADS, started])
    run(monkeypatch, "7", "--mode", "autodev")
    out = capsys.readouterr().out
    assert "  UNANSWERED src/x.py:6 WonderMr c61 untrusted\n" in out
    assert "    last: coderabbitai c62 TRUSTED: Reply finding\n" in out
    assert "    last: WonderMr c22 untrusted: <!-- autodev --> Fixed in abc1234.\n" in out
    assert "c31 TRUSTED\n    Finding three\n    last:" not in out  # one comment: no last line


def test_default_mode_prints_no_last_reply(monkeypatch, capsys, fake_gh):
    run(monkeypatch, "7")
    assert "    last:" not in capsys.readouterr().out


def test_show_refuses_resolve_mine_in_autodev_mode(fake_gh):
    with pytest.raises(ValueError):
        pr_threads.show(REPO, 7, ME, True, pr_threads.AUTODEV)
    assert fake_gh == []


@pytest.mark.parametrize("body, expected", [
    ("<!-- autodev -->", True),
    ("<!-- autodev -->\nFixed.", True),
    ("<!-- autodev -->\r\nFixed.", True),
    ("Fixed. <!-- autodev -->", False),
    (" <!-- autodev -->\nFixed.", False),
    ("<!-- autodev -->Fixed.", False),
    ("<!-- autodev:state {} -->", False),
    (None, False),
    (7, False),
])
def test_marker_is_the_first_line(body, expected):
    """#987: one rule reads the marker, `thread_check.marked`, which the broker shares
    (tests/test_schedules_broker.py); the helper's autodev answer is the account's marked comment."""
    assert thread_check.marked(body) is expected
    assert pr_threads.answered({"author": OWNER_ACCOUNT, "body": body}, ME, pr_threads.AUTODEV) is expected
    assert not hasattr(pr_threads, "marked")


@pytest.mark.parametrize("author, expected", [
    ({"__typename": "Bot", "login": BOT, "databaseId": BOT_ID}, True),
    ({"__typename": "Bot", "login": "copilot-pull-request-reviewer", "databaseId": COPILOT_ID}, True),
    ({"__typename": "Bot", "login": BOT, "databaseId": 1}, False),
    ({"__typename": "Bot", "login": BOT}, False),
    ({"__typename": "Bot", "login": f"{BOT}[bot]", "databaseId": BOT_ID}, False),
    ({"__typename": "User", "login": BOT, "databaseId": BOT_ID}, False),
    ({"login": BOT, "databaseId": BOT_ID}, False),
    (None, False),
])
def test_a_graphql_author_is_trusted_only_as_an_allowlisted_bot_node(author, expected):
    assert pr_threads.trusted(pr_threads.graphql_user({"author": author})) is expected


# A reviewer can answer after its thread was resolved, or resolve its own thread and reply
# in it ("not marking the finding as addressed yet"): read only for unresolved threads, such
# a reply is never seen, which is how two findings on #735 reached the merge unanswered.
LATE = thread("T_late", 7, comment(71, BOT, "Late finding"), comment(72, BOT, "Not addressed yet"), resolved=True)


def test_a_resolved_thread_where_someone_else_spoke_last_is_listed(monkeypatch, capsys, fake_gh):
    monkeypatch.setitem(globals(), "THREADS", [*THREADS, LATE])
    run(monkeypatch, "7")
    out = capsys.readouterr().out
    assert "#7 head aaaaaaa: 4 unresolved of 6 threads, 1 resolved with the last word not yours\n" in out
    assert "  LAST WORD NOT YOURS src/x.py:7 coderabbitai c71, resolved; last: coderabbitai c72\n    Late finding\n" in out
    assert "Old finding" not in out  # resolved, and the account spoke last
    # The listing needs no new field: the default query still reads no last-comment body.
    assert [args[3] for args in fake_gh if args[:2] == ("api", "graphql")] == [f"query={pr_threads.QUERY}"]


def test_resolve_mine_still_lists_but_never_touches_a_resolved_thread(monkeypatch, capsys, fake_gh):
    monkeypatch.setitem(globals(), "THREADS", [*THREADS, LATE])
    run(monkeypatch, "7", "--resolve-mine")
    out = capsys.readouterr().out
    assert "  LAST WORD NOT YOURS src/x.py:7 coderabbitai c71" in out
    assert all('threadId:"T_late"' not in m for m in mutations(fake_gh))


def serve_closed(monkeypatch, per_pr):
    """Answer the closed scan: the pull requests ``per_pr`` names, each with its own threads."""
    answer_recorded = pr_threads.gh

    def gh(*args):
        if args[:3] == ("api", "--paginate", "--slurp") and args[3].startswith(f"repos/{REPO}/pulls?state=closed"):
            return json.dumps([[{"number": n} for n in sorted(per_pr, reverse=True)]])
        if args[:2] == ("api", "graphql") and not args[3].startswith("query=mutation"):
            number = int(next(arg for arg in args if arg.startswith("n="))[2:])
            monkeypatch.setitem(globals(), "THREADS", per_pr[number])
        return answer_recorded(*args)

    monkeypatch.setattr(pr_threads, "gh", gh)


def test_closed_scan_keeps_a_pr_whose_only_outstanding_thread_is_resolved(monkeypatch, capsys, fake_gh):
    serve_closed(monkeypatch, {7: [THREADS[3], LATE], 8: [THREADS[3]]})
    run(monkeypatch, "--closed")
    out = capsys.readouterr().out
    assert "#7 head" in out and "LAST WORD NOT YOURS src/x.py:7" in out
    assert "#8 head" not in out


def test_closed_scan_in_autodev_mode_picks_prs_by_the_autodev_rule(monkeypatch, capsys, fake_gh):
    """The scan picks pull requests by the rule `show` lists threads with: in autodev mode a resolved
    thread whose last word is the cloud run's marked reply is answered and keeps no pull request in."""
    monkeypatch.setattr(sys.modules[__name__], "PR_AUTHOR", CLOUD_ACCOUNT)
    answered_by_cloud = thread("T_cloud", 3, comment(31, BOT, "Finding three"),
                               cloud(32, "<!-- autodev -->\nMoved to Follow-ups."), resolved=True)
    serve_closed(monkeypatch, {7: [answered_by_cloud, LATE], 8: [answered_by_cloud]})
    run(monkeypatch, "--closed", "--mode", "autodev")
    out = capsys.readouterr().out
    assert "#7 head" in out and "LAST WORD NOT YOURS src/x.py:7" in out
    assert "#8 head" not in out
    reads = [args[3] for args in fake_gh if args[:2] == ("api", "graphql") and not args[3].startswith("query=mutation")]
    assert reads and set(reads) == {f"query={pr_threads.AUTODEV_QUERY}"}


def test_autodev_mode_marks_the_trust_of_the_last_word(monkeypatch, capsys, fake_gh):
    monkeypatch.setitem(globals(), "THREADS", [*THREADS, LATE])
    run(monkeypatch, "7", "--mode", "autodev")
    out = capsys.readouterr().out
    assert "  LAST WORD NOT YOURS src/x.py:7 coderabbitai c71, resolved; last: coderabbitai c72 TRUSTED\n" in out
    # #987: under the shared account only the agent's marked reply is yours, so the owner's unmarked
    # reply on a resolved thread is listed too; the default mode keeps the account rule (above).
    assert f"  LAST WORD NOT YOURS src/x.py:4 coderabbitai c41, resolved; last: {ME} c42 untrusted\n" in out


@pytest.mark.parametrize("author, body, mode, listed", [
    (OWNER_ACCOUNT, "Fixed.", "default", False),
    (CLOUD_ACCOUNT, "<!-- autodev -->\nFixed.", "default", True),
    (OWNER_ACCOUNT, "<!-- autodev -->\nFixed.", "autodev", False),
    (CLOUD_ACCOUNT, "<!-- autodev -->\nFixed.", "autodev", False),
    (OWNER_ACCOUNT, "Fixed.", "autodev", True),
    (CLOUD_ACCOUNT, "Fixed.", "autodev", True),
    (TAKEN_LOGIN, "<!-- autodev -->\nFixed.", "autodev", True),
    (OWNERS_LOGIN, "<!-- autodev -->\nFixed.", "autodev", True),
])
def test_a_resolved_threads_last_word_is_yours_by_the_modes_rule(monkeypatch, author, body, mode, listed):
    """#987: in autodev mode the marker decides for both accepted identities, the account and the pull
    request's author, each told by node type and account ID; the default mode counts any comment of the
    account."""
    resolved = {"id": "T_r", "isResolved": True, "first": {"nodes": [comment(11, BOT, "Finding")]},
                "last": {"nodes": [by(12, author, body)]}}
    assert pr_threads.last_word_not_yours(resolved, ME, mode, CLOUD_ACCOUNT) is listed


# --- the thread check (#987) ---------------------------------------------------------------------------

def note(database_id, author, body="Finding"):
    """A comment as the rule reads it."""
    return {"databaseId": database_id, "author": {"login": author}, "body": body}


def checked(*comments, resolved=False):
    return {"id": f"T{comments[0]['databaseId']}" if comments else "T0", "isResolved": resolved,
            "path": "src/x.py", "line": 1, "comments": list(comments)}


def yours(comment):
    """The default mode's rule: any comment of the account."""
    return pr_threads.answered(comment, ME, pr_threads.DEFAULT)


def reasons(decision):
    return [(verdict.comment, verdict.reason) for verdict in decision.blocking]


def test_the_check_is_the_shared_rule():
    # The broker's gh.check_complete uses the same module (tests/test_schedules_broker.py); the broker
    # is not imported here, since its socket service needs POSIX signals and this file runs everywhere.
    assert pr_threads.thread_check() is thread_check


def test_an_unresolved_thread_blocks_answered_or_not():
    decision = thread_check.decide([checked(note(1, BOT), note(2, ME, "Fixed.")), checked(note(3, BOT))], yours)
    assert not decision.passed
    assert reasons(decision) == [(1, "unresolved, answered"),
                                 (3, "unresolved, and c3 by coderabbitai waits for an answer")]


def test_a_resolved_thread_whose_last_word_is_not_ours_blocks():
    decision = thread_check.decide([checked(note(1, ME, "Why x?"), note(2, BOT, "Reply"), resolved=True),
                                    checked(note(3, BOT), note(4, ME, "Fixed."), resolved=True)], yours)
    assert reasons(decision) == [(1, "resolved, but c2 by coderabbitai waits for an answer")]


def test_an_answer_in_the_thread_answers_every_comment_before_it_and_none_after():
    answered = checked(note(1, BOT), note(2, "someone"), note(3, ME, "Both fixed."), resolved=True)
    late = checked(note(4, BOT), note(5, ME, "Fixed."), note(6, BOT, "Not yet"), note(7, "someone"), resolved=True)
    assert reasons(thread_check.decide([answered, late], yours)) == [
        (4, "resolved, but c7 by someone waits for an answer")]
    assert [comment["databaseId"] for comment in thread_check.waiting(late["comments"], yours)] == [6, 7]


def test_a_comment_answered_elsewhere_counts_for_itself_only():
    """A runner session answers in a pull request comment: a handled comment is answered, but it does
    not answer an earlier comment, as a reply in the thread would."""
    one = checked(note(1, BOT), resolved=True)
    two = checked(note(2, BOT), note(3, BOT, "Another finding"), resolved=True)
    assert thread_check.decide([one], yours, handled={1}).passed
    assert reasons(thread_check.decide([two], yours, handled={3})) == [
        (2, "resolved, but c2 by coderabbitai waits for an answer")]
    assert reasons(thread_check.decide([two], yours, handled={2})) == [
        (2, "resolved, but c3 by coderabbitai waits for an answer")]


def test_a_thread_the_owner_said_does_not_block_is_exempt():
    open_thread, other = checked(note(1, "someone", "Please rename")), checked(note(5, BOT))
    decision = thread_check.decide([open_thread, other], yours, exempt={1: 1})
    assert reasons(decision) == [(5, "unresolved, and c5 by coderabbitai waits for an answer")]
    assert [(verdict.comment, verdict.reason) for verdict in decision.exempt] == [
        (1, "unresolved, and c1 by someone waits for an answer")]
    assert thread_check.decide([open_thread, other], yours, exempt={1: 1, 5: 5}).passed


def test_an_exemption_covers_the_comments_the_owner_saw_and_no_later_one():
    """#987 review: an exemption names the thread by its first comment and the newest comment the owner
    saw in it, so a finding that arrives after the owner's decision blocks the thread again."""
    later = checked(note(9, "someone", "Nit"), note(10, BOT, "A new finding after the exemption"))
    assert reasons(thread_check.decide([later], yours, exempt={9: 9})) == [
        (9, "unresolved, and c10 by coderabbitai waits for an answer; the exemption covers only the comments "
            "up to c9")]
    assert [verdict.comment for verdict in thread_check.decide([later], yours, exempt={9: 10}).exempt] == [9]
    # An answer of ours after the newest comment the owner saw answers what came after it too.
    answered = checked(note(9, "someone", "Nit"), note(10, BOT, "A finding"), note(11, ME, "Fixed."))
    assert thread_check.decide([answered], yours, exempt={9: 9}).passed
    # A newest comment the check does not read in the thread covers nothing that waits.
    assert not thread_check.decide([later], yours, exempt={9: 99999}).passed
    assert thread_check.waiting_after(later, 9, yours) == [later["comments"][1]]
    assert thread_check.waiting_after(later, 99999, yours) == later["comments"]


def test_a_thread_whose_comments_cannot_be_read_blocks():
    assert reasons(thread_check.decide([checked(resolved=True)], yours)) == [
        (None, "its comments could not be read")]


@pytest.mark.parametrize("author, body, mode, passes", [
    (OWNER_ACCOUNT, "Fixed.", "default", True),
    (OWNER_ACCOUNT, "<!-- autodev -->\nFixed.", "default", True),
    (CLOUD_ACCOUNT, "<!-- autodev -->\nFixed.", "default", False),
    (OWNER_ACCOUNT, "<!-- autodev -->\nFixed.", "autodev", True),
    (CLOUD_ACCOUNT, "<!-- autodev -->\nFixed.", "autodev", True),
    (OWNER_ACCOUNT, "Fixed.", "autodev", False),
    (CLOUD_ACCOUNT, "Fixed.", "autodev", False),
    ({"__typename": "User", "login": "someone", "databaseId": 4}, "<!-- autodev -->\nFixed.", "autodev", False),
    # A login tells no account (#987 review): neither impostor is the agent, marked or not.
    (TAKEN_LOGIN, "<!-- autodev -->\nFixed.", "autodev", False),
    (OWNERS_LOGIN, "<!-- autodev -->\nFixed.", "autodev", False),
])
def test_in_autodev_mode_only_the_agents_marked_reply_answers_for_both_identities(author, body, mode, passes):
    """The owner account (a User with OWNER_ID) and the pull request's author (``CLOUD_ACCOUNT`` here), each
    told by node type and account ID as the broker tells them, answer only with the marker in autodev mode,
    where the owner shares the account; the default mode counts the account's every comment."""
    thread_ = checked(note(1, BOT), by(2, author, body), resolved=True)
    decision = thread_check.decide([thread_], lambda c: pr_threads.answered(c, ME, mode, CLOUD_ACCOUNT))
    assert decision.passed is passes


def test_in_autodev_mode_an_author_without_type_and_id_is_never_the_agent():
    """GitHub answers a deleted account as a null author, and reads no ID for a node type the query names
    no fragment for: neither has an account to tell, so neither is the agent, even when the pull request's
    author has none either."""
    for author in (None, {"__typename": "Mannequin", "login": AGENT}):
        reply = by(2, author, "<!-- autodev -->\nFixed.")
        for agent in (None, {"__typename": "Mannequin", "login": AGENT}, CLOUD_ACCOUNT):
            assert not pr_threads.answered(reply, ME, pr_threads.AUTODEV, agent), (author, agent)


def check(monkeypatch, *argv):
    """``pr_threads.py 7 --check-complete`` with ``argv``: its exit code."""
    with pytest.raises(SystemExit) as raised:
        run(monkeypatch, "7", "--check-complete", *argv)
    return raised.value.code


def test_check_complete_passes_with_exit_zero(monkeypatch, capsys, fake_gh):
    monkeypatch.setitem(globals(), "THREADS", [THREADS[3]])
    assert check(monkeypatch) == 0
    assert capsys.readouterr().out == "#7 head aaaaaaa: the thread check passes on 1 thread\n"
    assert mutations(fake_gh) == []


def test_check_complete_prints_each_blocking_thread_and_exits_one(monkeypatch, capsys, fake_gh):
    assert check(monkeypatch) == pr_threads.BLOCKED
    out = capsys.readouterr().out
    assert out.startswith("#7 head aaaaaaa: the thread check fails: 4 of 5 threads block\n")
    assert "  BLOCKS src/x.py:1 c11: unresolved, answered\n" in out
    assert "  BLOCKS src/x.py:3 c31: unresolved, and c31 by coderabbitai waits for an answer\n" in out
    assert "  BLOCKS src/x.py:5 c51: unresolved, and c51 by coderabbitai waits for an answer\n" in out
    assert "src/x.py:4" not in out  # resolved, and the account spoke last
    assert "REVIEW" not in out and mutations(fake_gh) == []
    # The check reads what the listing reads.
    assert [args[3] for args in fake_gh if args[:2] == ("api", "graphql")] == [f"query={pr_threads.QUERY}"]


def test_check_complete_in_autodev_mode_needs_the_marker_and_names_the_owners_threads(monkeypatch, capsys, fake_gh):
    assert check(monkeypatch, "--mode", "autodev") == pr_threads.BLOCKED
    out = capsys.readouterr().out
    assert f"  BLOCKS src/x.py:1 c11: unresolved, and c12 by {ME} waits for an answer\n" in out
    assert "  BLOCKS src/x.py:2 c21: unresolved, answered\n" in out
    assert f"  BLOCKS src/x.py:4 c41: resolved, but c42 by {ME} waits for an answer\n" in out
    # Item 6 lets the agent resolve only an allowlisted bot's thread or its own: a User with a bot's
    # login started this one, so the owner decides it.
    assert ("  BLOCKS src/x.py:5 c51: unresolved, and c51 by coderabbitai waits for an answer; item 6 leaves "
            "it to the owner, who resolves it once the agent's marked reply follows its newest comment, "
            "or exempts it (--exempt c51@c51)\n") in out
    assert out.count("item 6") == 1
    assert [args[3] for args in fake_gh if args[:2] == ("api", "graphql")] == [f"query={pr_threads.AUTODEV_QUERY}"]


def test_check_complete_exempts_the_threads_the_owner_said_do_not_block(monkeypatch, capsys, fake_gh):
    code = check(monkeypatch, "--exempt", "c11@c12", "--exempt", "21@22", "--exempt", "discussion_r31@c31",
                 "--exempt", "https://github.com/IEZhu/Agents/pull/7#discussion_r51@c51", "--exempt", "c999@c999")
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith("#7 head aaaaaaa: the thread check passes on 5 threads, 4 exempt\n")
    assert "  EXEMPT src/x.py:3 c31@c31: unresolved, and c31 by coderabbitai waits for an answer\n" in out
    assert "  EXEMPT c999@c999: no thread of #7 starts with this comment\n" in out
    assert "BLOCKS" not in out


def test_check_complete_exempts_only_the_named_thread(monkeypatch, capsys, fake_gh):
    assert check(monkeypatch, "--exempt", "c31@c31") == pr_threads.BLOCKED
    out = capsys.readouterr().out
    assert "  EXEMPT src/x.py:3 c31@c31:" in out and "  BLOCKS src/x.py:5 c51:" in out


def test_check_complete_blocks_an_exempt_thread_again_on_a_later_comment(monkeypatch, capsys, fake_gh):
    """The owner exempted the thread when its newest comment was c71; c72 came later and waits."""
    monkeypatch.setitem(globals(), "THREADS", [LATE])
    assert check(monkeypatch, "--exempt", "c71@c71") == pr_threads.BLOCKED
    out = capsys.readouterr().out
    assert ("  BLOCKS src/x.py:7 c71: resolved, but c72 by coderabbitai waits for an answer; the exemption covers "
            "only the comments up to c71\n") in out
    assert "EXEMPT" not in out  # the thread is known, so the exemption is not reported as naming none
    assert check(monkeypatch, "--exempt", "c71@c72") == 0
    assert "  EXEMPT src/x.py:7 c71@c72: resolved, but c72 by coderabbitai waits for an answer\n" in (
        capsys.readouterr().out)


def test_check_complete_in_autodev_mode_leaves_a_lapsed_exemption_to_the_owner(monkeypatch, capsys, fake_gh):
    """#987 review: the owner exempted a thread item 6 leaves to them when its newest comment was c81, and
    c82 came later. The hint used to offer `--exempt c81@c82`, which covers a comment the owner has not
    seen and passes when rerun; it now names the lapse and leaves the newest comment to the owner."""
    monkeypatch.setitem(globals(), "THREADS", [
        thread("T_lapsed", 8, owner(81, "Please rename x."), comment(82, BOT, "A new finding: y breaks."))])
    assert check(monkeypatch, "--mode", "autodev", "--exempt", "c81@c81") == pr_threads.BLOCKED
    out = capsys.readouterr().out
    assert out == ("#7 head aaaaaaa: the thread check fails: 1 of 1 thread blocks\n"
                   "  BLOCKS src/x.py:8 c81: unresolved, and c82 by coderabbitai waits for an answer; the exemption "
                   "covers only the comments up to c81; item 6 leaves it to the owner, who resolves it once the "
                   "agent's marked reply follows its newest comment, or decides again whether it blocks, since the "
                   "exemption lapsed (--exempt c81@c<newest the owner saw>)\n")
    # The placeholder names no exemption, so the hint cannot be passed back as it stands.
    assert check(monkeypatch, "--mode", "autodev", "--exempt", "c81@c<newest the owner saw>") == 2
    assert "names no exemption" in capsys.readouterr().err


def test_check_complete_in_autodev_mode_passes_the_agents_resolved_one_comment_thread(monkeypatch, capsys, fake_gh):
    """#987 review: the check reads a one-comment thread by its first comment, so the query reads a User's
    account ID there too. The owner account's marked comment, alone in a resolved thread, is the agent's
    answer, and the thread is the agent's own: the check passes, with no hint that leaves it to the owner."""
    own = owner(91, "<!-- autodev -->\nKept x for the old callers.")
    monkeypatch.setitem(globals(), "THREADS", [thread("T_own", 9, own, own, resolved=True)])
    assert check(monkeypatch, "--mode", "autodev") == 0
    assert capsys.readouterr().out == "#7 head aaaaaaa: the thread check passes on 1 thread\n"


@pytest.mark.parametrize("first_id, last_id", [(None, None), (101, None), (None, 102), (101, "102"), (True, True)])
def test_check_complete_fails_closed_on_a_comment_without_its_database_id(monkeypatch, capsys, fake_gh,
                                                                         first_id, last_id):
    """#1021 review: GitHub declares a review comment's databaseId nullable, and the check tells a thread's
    first and last comment apart by it. Two comments without one counted as one, so a bot's reply after the
    account's comment was never read and the resolved thread passed; a comment the check cannot name by its
    ID makes the check unable to run."""
    monkeypatch.setitem(globals(), "THREADS", [
        thread("T_null", 1, owner(first_id, "Why x?"), comment(last_id, BOT, "A new finding"), resolved=True)])
    assert check(monkeypatch) == pr_threads.UNCHECKED
    captured = capsys.readouterr()
    assert "the thread check cannot run, so it does not pass: ValueError: " in captured.err
    assert "database ID" in captured.err and captured.out == ""


def refusing(monkeypatch, failure):
    """``gh`` that answers ``failure`` for the thread listing."""
    answer_recorded = pr_threads.gh

    def gh(*args):
        if args[:2] == ("api", "graphql"):
            return failure(args)
        return answer_recorded(*args)

    monkeypatch.setattr(pr_threads, "gh", gh)


def broker_refusal(args):
    # In a runner session `gh` is the broker's client, which has no raw API operation.
    raise subprocess.CalledProcessError(1, ["gh", *args], stderr="gh: unknown request type: 'gh.api'")


@pytest.mark.parametrize("failure", [
    broker_refusal,
    lambda args: json.dumps({"data": None, "errors": [{"message": "GraphQL is not available"}]}),
    lambda args: json.dumps({"data": {"repository": {"pullRequest": None}}}),
    lambda args: "not json",
], ids=["broker-refusal", "graphql-errors", "no-pull-request", "not-json"])
def test_check_complete_fails_closed_when_the_listing_is_refused(monkeypatch, capsys, fake_gh, failure):
    refusing(monkeypatch, failure)
    assert check(monkeypatch) == pr_threads.UNCHECKED
    captured = capsys.readouterr()
    assert "#7: the thread check cannot run, so it does not pass: " in captured.err
    assert "passes" not in captured.out


def paged(monkeypatch, *pages):
    """``gh`` that answers the thread listing page by page, each page ``(threads, pageInfo)``. A request
    past the last page fails the test, so a listing that would loop stops."""
    answer_recorded, left = pr_threads.gh, list(pages)

    def gh(*args):
        if args[:2] != ("api", "graphql") or args[3].startswith("query=mutation"):
            return answer_recorded(*args)
        if not left:
            pytest.fail("the listing asked for a page past the last one")
        threads_, page_info = left.pop(0)
        monkeypatch.setitem(globals(), "THREADS", threads_)
        answer = json.loads(answer_recorded(*args))
        answer["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"] = page_info
        return json.dumps(answer)

    monkeypatch.setattr(pr_threads, "gh", gh)


def test_check_complete_reads_each_page_by_its_cursor(monkeypatch, capsys, fake_gh):
    paged(monkeypatch, ([THREADS[3]], {"hasNextPage": True, "endCursor": "c1"}),
          ([THREADS[2]], {"hasNextPage": False, "endCursor": None}))
    assert check(monkeypatch) == pr_threads.BLOCKED
    assert "the thread check fails: 1 of 2 threads blocks\n" in capsys.readouterr().out
    reads = [args for args in fake_gh if args[:2] == ("api", "graphql")]
    assert ["after=c1" in args for args in reads] == [False, True]


@pytest.mark.parametrize("pages", [
    # A next page without its cursor asked for the first page again, without end.
    [([THREADS[3]], {"hasNextPage": True, "endCursor": None})],
    [([THREADS[3]], {"hasNextPage": True, "endCursor": ""})],
    # A cursor GitHub gave before asked for a page already read, without end.
    [([THREADS[3]], {"hasNextPage": True, "endCursor": "c1"}),
     ([THREADS[0]], {"hasNextPage": True, "endCursor": "c1"})],
    [([THREADS[3]], {"hasNextPage": True, "endCursor": "c1"}), ([THREADS[0]], {"hasNextPage": True, "endCursor": "c2"}),
     ([THREADS[1]], {"hasNextPage": True, "endCursor": "c1"})],
    # A page that did not say whether another follows ended the listing before a thread that blocks.
    [([THREADS[3]], {"hasNextPage": None, "endCursor": "c1"}),
     ([THREADS[2]], {"hasNextPage": False, "endCursor": None})],
], ids=["no-cursor", "empty-cursor", "repeated-cursor", "cursor-cycle", "null-has-next-page"])
def test_check_complete_fails_closed_on_a_page_it_cannot_follow(monkeypatch, capsys, fake_gh, pages):
    """#1021 review: the listing pages by GitHub's cursor, so a page that names no new cursor for the next
    one, or does not say whether one follows, is a listing the helper cannot read whole: the check cannot
    run, rather than loop or pass on the threads it read."""
    paged(monkeypatch, *pages)
    assert check(monkeypatch) == pr_threads.UNCHECKED
    captured = capsys.readouterr()
    assert "#7: the thread check cannot run, so it does not pass: ValueError: " in captured.err
    assert captured.out == ""


@pytest.mark.parametrize("first, second, argv", [
    # The same copy twice passed "on 2 threads".
    (THREADS[3], THREADS[3], []),
    # Two copies that differ: each verdict got the hint of the copy listed last, so the one blocking on
    # c82 offered to exempt the thread up to c83.
    (thread("T_dup", 8, owner(81, "Please rename x."), comment(82, BOT, "A finding.")),
     thread("T_dup", 8, owner(81, "Please rename x."), comment(83, BOT, "Another finding.")), ["--mode", "autodev"]),
], ids=["same-copy", "differing-copies"])
def test_check_complete_fails_closed_on_a_thread_listed_twice(monkeypatch, capsys, fake_gh, first, second, argv):
    """#1021 review: a thread GitHub lists on two pages means the pages are not one listing, which the
    check counted twice and paired by thread ID with the copy listed last; it cannot run instead."""
    paged(monkeypatch, ([first], {"hasNextPage": True, "endCursor": "c1"}),
          ([second], {"hasNextPage": False, "endCursor": None}))
    assert check(monkeypatch, *argv) == pr_threads.UNCHECKED
    captured = capsys.readouterr()
    assert f"ValueError: GitHub listed review thread {first['id']} twice" in captured.err
    assert captured.out == ""


def test_check_complete_fails_closed_without_gh(monkeypatch, capsys):
    def missing(*args):
        raise FileNotFoundError(2, "No such file or directory", "gh")

    monkeypatch.setattr(pr_threads, "gh", missing)
    assert check(monkeypatch) == pr_threads.UNCHECKED
    assert "FileNotFoundError" in capsys.readouterr().err


@pytest.mark.parametrize("argv, error", [
    (["7", "--exempt", "c1@c1"], "--exempt is used only with --check-complete"),
    (["--check-complete"], "--check-complete takes one PR number"),
    (["7", "--check-complete", "--closed"], "--check-complete takes one PR number"),
    (["7", "--check-complete", "--resolve-mine"], "--check-complete takes one PR number"),
    (["7", "--check-complete", "--exempt", "PRRT_x"], "names no exemption"),
    # The first comment alone would let a later finding pass (#987 review): the newest one is required.
    (["7", "--check-complete", "--exempt", "c1"], "names no exemption"),
    (["7", "--check-complete", "--exempt", "c1@"], "names no exemption"),
])
def test_check_complete_refuses_wrong_arguments_before_any_gh_call(monkeypatch, capsys, fake_gh, argv, error):
    with pytest.raises(SystemExit) as raised:
        run(monkeypatch, *argv)
    assert raised.value.code == 2
    assert error in capsys.readouterr().err
    assert fake_gh == []


def test_autodev_mode_counts_a_marked_reply_of_the_pull_requests_author(monkeypatch, capsys, fake_gh):
    """A cloud run opens its pull request and replies from an account of its own: its marked reply
    answers a thread, its unmarked comment does not, and in the default mode neither counts. The helper
    tells that account by the node type and account ID GitHub answers for the pull request's author, so
    a marked reply of an account that only shares a login answers nothing (#987 review)."""
    monkeypatch.setattr(sys.modules[__name__], "PR_AUTHOR", CLOUD_ACCOUNT)
    monkeypatch.setattr(sys.modules[__name__], "THREADS", [
        thread("T_cloud", 1, comment(11, BOT, "Finding one"), cloud(12, "<!-- autodev -->\nFixed in abc1234.")),
        thread("T_plain", 2, comment(21, BOT, "Finding two"), cloud(22, "Fixed.")),
        thread("T_late", 3, comment(31, BOT, "Finding three"), cloud(32, "<!-- autodev -->\nMoved to Follow-ups."),
               resolved=True),
        thread("T_taken", 4, comment(41, BOT, "Finding four"), by(42, TAKEN_LOGIN, "<!-- autodev -->\nFixed.")),
        thread("T_named", 5, comment(51, BOT, "Finding five"), by(52, OWNERS_LOGIN, "<!-- autodev -->\nFixed.")),
    ])
    run(monkeypatch, "7", "--mode", "autodev")
    out = capsys.readouterr().out
    assert "  answered src/x.py:1 coderabbitai c11 TRUSTED\n" in out
    assert "  UNANSWERED src/x.py:2 coderabbitai c21 TRUSTED\n" in out
    assert "LAST WORD NOT YOURS src/x.py:3" not in out
    assert "  UNANSWERED src/x.py:4 coderabbitai c41 TRUSTED\n" in out
    assert "  UNANSWERED src/x.py:5 coderabbitai c51 TRUSTED\n" in out
    run(monkeypatch, "7")
    out = capsys.readouterr().out
    assert "  UNANSWERED src/x.py:1 coderabbitai c11\n" in out
    assert "LAST WORD NOT YOURS src/x.py:3" in out


def test_autodev_mode_counts_a_marked_reply_of_an_app_that_opened_the_pull_request(monkeypatch, capsys, fake_gh):
    """#987 review: a cloud run that opens its pull request and replies as an app has a Bot node as the
    pull request's author, so the query reads a Bot's account ID for that author as well, and the app's
    marked reply answers the thread."""
    monkeypatch.setattr(sys.modules[__name__], "PR_AUTHOR", CLOUD_APP)
    monkeypatch.setattr(sys.modules[__name__], "THREADS", [
        thread("T_app", 1, comment(11, BOT, "Finding one"), by(12, CLOUD_APP, "<!-- autodev -->\nFixed in abc1234."))])
    run(monkeypatch, "7", "--mode", "autodev")
    assert "  answered src/x.py:1 coderabbitai c11 TRUSTED\n" in capsys.readouterr().out

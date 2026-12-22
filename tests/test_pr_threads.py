"""The PR thread helper in its default mode and in the autodev mode of flows/pr-review.md (#346).

Offline: `gh` is replaced by a fake that answers from recorded shapes and records every call.
The fake's GraphQL answer holds only the comment fields the query asks for, as GitHub's does.
"""
import importlib.util
import json
from pathlib import Path
import re
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pr_threads", ROOT / "scripts" / "dev" / "pr_threads.py")
pr_threads = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_threads)

REPO, ME, HEAD, OLD = "IEZhu/Agents", "WonderMr", "a" * 40, "b" * 40
PR_AUTHOR = ME  # the pull request's author; a cloud run opens its own from another account
AGENT = "agent-account"
OWNER_ID, BOT, BOT_ID = 5370211, "coderabbitai", 136622811  # GraphQL names the bot without `[bot]`
COPILOT, COPILOT_ID = "copilot-pull-request-reviewer[bot]", 175728472


def comment(database_id, author, body, kind="Bot", account_id=BOT_ID):
    return {"databaseId": database_id, "author": {"__typename": kind, "login": author, "databaseId": account_id},
            "body": body}


def owner(database_id, body):
    return comment(database_id, ME, body, "User", OWNER_ID)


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


def selection(query, alias):
    """The fields a GraphQL query selects for each comment of ``alias`` (``first`` or ``last``)."""
    start = query.index("nodes{", query.index(f"{alias}:comments(")) + len("nodes{")
    depth, end = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(query[end], 0)
        end += 1
    return query[start:end - 1]


def answer(node, fields):
    """A recorded comment as GitHub answers ``fields``: only what they name."""
    author = node["author"]
    shaped = {"databaseId": node["databaseId"], "author": {"login": author["login"]}}
    if "__typename" in fields:
        shaped["author"]["__typename"] = author["__typename"]
    if "... on Bot{databaseId}" in fields and author["__typename"] == "Bot":
        shaped["author"]["databaseId"] = author["databaseId"]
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
            if "author{login} reviewThreads" in query:
                pull["author"] = {"login": PR_AUTHOR}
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
    ("<!-- autodev:state {} -->", False),
    (None, False),
])
def test_marker_is_the_first_line(body, expected):
    assert pr_threads.marked(body) is expected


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
    monkeypatch.setattr(sys.modules[__name__], "PR_AUTHOR", AGENT)
    cloud = thread("T_cloud", 3, comment(31, BOT, "Finding three"),
                   comment(32, AGENT, "<!-- autodev -->\nMoved to Follow-ups.", "User", 7), resolved=True)
    serve_closed(monkeypatch, {7: [cloud, LATE], 8: [cloud]})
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
    (ME, "Fixed.", "default", False),
    (AGENT, "<!-- autodev -->\nFixed.", "default", True),
    (ME, "<!-- autodev -->\nFixed.", "autodev", False),
    (AGENT, "<!-- autodev -->\nFixed.", "autodev", False),
    (ME, "Fixed.", "autodev", True),
    (AGENT, "Fixed.", "autodev", True),
])
def test_a_resolved_threads_last_word_is_yours_by_the_modes_rule(monkeypatch, author, body, mode, listed):
    """#987: in autodev mode the marker decides for both accepted identities, the account and the pull
    request's author; the default mode counts any comment of the account."""
    resolved = {"id": "T_r", "isResolved": True, "first": {"nodes": [comment(11, BOT, "Finding")]},
                "last": {"nodes": [comment(12, author, body, "User", 7)]}}
    assert pr_threads.last_word_not_yours(resolved, ME, mode, AGENT) is listed


def test_autodev_mode_counts_a_marked_reply_of_the_pull_requests_author(monkeypatch, capsys, fake_gh):
    """A cloud run opens its pull request and replies from an account of its own: its marked reply
    answers a thread, its unmarked comment does not, and in the default mode neither counts."""
    monkeypatch.setattr(sys.modules[__name__], "PR_AUTHOR", AGENT)
    monkeypatch.setattr(sys.modules[__name__], "THREADS", [
        thread("T_cloud", 1, comment(11, BOT, "Finding one"),
               comment(12, AGENT, "<!-- autodev -->\nFixed in abc1234.", "User", 7)),
        thread("T_plain", 2, comment(21, BOT, "Finding two"), comment(22, AGENT, "Fixed.", "User", 7)),
        thread("T_late", 3, comment(31, BOT, "Finding three"),
               comment(32, AGENT, "<!-- autodev -->\nMoved to Follow-ups.", "User", 7), resolved=True),
    ])
    run(monkeypatch, "7", "--mode", "autodev")
    out = capsys.readouterr().out
    assert "  answered src/x.py:1 coderabbitai c11 TRUSTED\n" in out
    assert "  UNANSWERED src/x.py:2 coderabbitai c21 TRUSTED\n" in out
    assert "LAST WORD NOT YOURS src/x.py:3" not in out
    run(monkeypatch, "7")
    out = capsys.readouterr().out
    assert "  UNANSWERED src/x.py:1 coderabbitai c11\n" in out
    assert "LAST WORD NOT YOURS src/x.py:3" in out

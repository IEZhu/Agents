"""Review threads of a pull request: what is unanswered, resolving the answered ones, and the thread check.

    python scripts/dev/pr_threads.py 95                  # unresolved threads + reviews on the head
    python scripts/dev/pr_threads.py 95 --resolve-mine   # resolve threads whose last comment is yours
    python scripts/dev/pr_threads.py --closed            # every merged/closed PR with an unresolved thread or a late reply
    python scripts/dev/pr_threads.py 95 --mode autodev   # a self-development PR (flows/pr-review.md#autodev-mode)
    python scripts/dev/pr_threads.py 95 --check-complete [--mode autodev] [--exempt c123@c130]  # the thread check

"Yours" is the account `gh` is logged in as. A thread is answered once its last
comment is yours; resolve it only after the reply says what was done (the fix commit,
or why the finding was declined). Reviewers also put findings in the review body
("Previously missed", overview notes) rather than a thread: those are printed for
reviews on the current head so they are not overlooked.

A resolved thread whose last comment is not yours is printed too, as LAST WORD NOT
YOURS: a reviewer can reply after a thread was resolved, or resolve it itself and then
reply, and such a reply ("not marking the finding as addressed yet") is easy to miss
when only unresolved threads are read. Its comment id names the reply to open.

In `autodev` mode the owner and self-development share one account (docs/autodev-plan.md
5.1), so the login cannot tell them apart: a thread counts as answered only when its last
comment starts with the agent marker line (`thread_check.marked`, the rule the broker reads it
by) and comes from that account or from the pull request's author, the account a cloud run
opens its pull requests and writes its replies from. Both are told by node type and account
ID, never by login, as the broker tells the account: a `User` with `gate.OWNER_ID`.
The same rule picks the resolved threads listed as LAST WORD NOT YOURS, so the owner's unmarked
reply on a resolved thread is listed too (#987). The owner's reviews on the head are printed
even when `gh` is logged in as the owner, and `--resolve-mine` is refused. Each thread
and review is also marked TRUSTED or untrusted: only an allowlisted bot, by login and
numeric account ID (`gate.trusted_bot`), is a trusted source of findings (design 5.2).

`--check-complete` makes the thread check of flows/pr-review.md (step 5, and autodev items 8
and 10) and exits 0 when the threads allow completion, 1 when a thread blocks, each printed with
its reason, and 2 when the check cannot run: a listing `gh` or the broker refuses, or one it
cannot read whole, such as a page without a new cursor, does not pass.
The rule is `src.schedules.thread_check`, which the broker's `gh.check_complete` shares: a thread
blocks while it is unresolved, or while a comment in it has no answer of yours after it, with
"yours" as above for the mode. `--exempt c123@c130` names a thread the owner said does not block
by its first comment as the check prints it (`c123`, or the number of its `#discussion_r123`
link), and the newest comment the owner saw in it (`c130`): the thread stays exempt only while no
comment after that one waits for an answer, so a later finding blocks it again.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

DEFAULT, AUTODEV = "default", "autodev"
REPO_ROOT = Path(__file__).resolve().parents[2]
BLOCKED, UNCHECKED = 1, 2  # exit codes of --check-complete besides 0, the pass
# An exemption: the thread's first comment as the check prints it, its number or its review link,
# then `@` and the newest comment the owner saw in the thread.
EXEMPT_ID = re.compile(r"(?:c|(?:https://github\.com/\S+)?#?discussion_r)?([0-9]{1,20})@c?([0-9]{1,20})")

# Threads are paged with a cursor; each thread's first comment (the finding) and last
# comment (who spoke last) are fetched directly, so long threads need no paging.
QUERY = """query($owner:String!,$name:String!,$n:Int!,$after:String){repository(owner:$owner,name:$name){
  pullRequest(number:$n){headRefOid reviewThreads(first:100,after:$after){
    pageInfo{hasNextPage endCursor}
    nodes{id isResolved path line
      first:comments(first:1){nodes{databaseId author{login} body}}
      last:comments(last:1){nodes{databaseId author{login}}}}}}}}"""
# Autodev mode also reads the last comment's body (the marker) and each author's node type and account
# ID, the pull request's author's too: the allowlisted bots and the agent are told by them, never by a
# login, as the broker's thread query reads them.
AUTODEV_QUERY = """query($owner:String!,$name:String!,$n:Int!,$after:String){repository(owner:$owner,name:$name){
  pullRequest(number:$n){headRefOid author{__typename login ... on Bot{databaseId} ... on User{databaseId}}
    reviewThreads(first:100,after:$after){
    pageInfo{hasNextPage endCursor}
    nodes{id isResolved path line
      first:comments(first:1){nodes{databaseId author{__typename login ... on Bot{databaseId} ... on User{databaseId}} body}}
      last:comments(last:1){nodes{databaseId author{__typename login ... on Bot{databaseId} ... on User{databaseId}} body}}}}}}}"""


def gh(*args: str) -> str:
    return subprocess.check_output(["gh", *args], text=True)


def threads(owner: str, name: str, number: int, query: str = QUERY) -> tuple[str, list[dict], dict | None]:
    """The head, every review thread, and the pull request's author node when the query asks for it. A page
    that does not say whether another follows, or names no cursor for it that GitHub has not given before,
    is a listing the helper cannot read whole: it raises ValueError rather than loop or stop early. So does
    a thread listed twice, since the pages are then not one listing."""
    nodes, after, cursors = [], None, set()
    while True:
        args = ["api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"n={number}"]
        if after:
            args += ["-f", f"after={after}"]
        answer = json.loads(gh(*args))
        if answer.get("errors"):
            raise ValueError(f"GitHub answered with errors: {answer['errors']}")
        data = answer["data"]["repository"]["pullRequest"]
        page = data["reviewThreads"]
        nodes += page["nodes"]
        more = page["pageInfo"]["hasNextPage"]
        if not isinstance(more, bool):
            raise ValueError("GitHub gave a page of review threads without saying whether another follows")
        if not more:
            listed = set()
            for node in nodes:
                if node["id"] in listed:
                    raise ValueError(f"GitHub listed review thread {node['id']} twice")
                listed.add(node["id"])
            return data["headRefOid"], nodes, data.get("author")
        after = page["pageInfo"]["endCursor"]
        if not isinstance(after, str) or not after or after in cursors:
            raise ValueError("GitHub gave a next page of review threads without a new cursor")
        cursors.add(after)


def login(node: dict | None) -> str:
    """GitHub returns a null author for deleted accounts."""
    return ((node or {}).get("author") or {}).get("login") or "ghost"


def _on_path() -> None:
    """Make this checkout's `src` importable whichever repository the helper is run from."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))


def trusted(user: dict | None) -> bool:
    """An allowlisted bot by login and integer account ID (REST shape): `gate.trusted_bot`,
    imported only in autodev mode, so the default mode needs nothing but `gh`."""
    _on_path()
    from src.schedules.gate import trusted_bot

    return trusted_bot(user)


def graphql_user(comment: dict | None) -> dict | None:
    """A GraphQL comment author in the REST shape `trusted` reads, as the broker builds it: a
    `Bot` node's login without `[bot]` gets it appended; a `User` or a deleted account is no bot."""
    author = (comment or {}).get("author") or {}
    if author.get("__typename") != "Bot" or not isinstance(author.get("login"), str):
        return None
    return {"login": author["login"] + "[bot]", "id": author.get("databaseId")}


def trust(user: dict | None) -> str:
    return "TRUSTED" if trusted(user) else "untrusted"


def last_word_not_yours(thread: dict, me: str, mode: str = DEFAULT, agent: dict | None = None) -> bool:
    """Resolved, but the last comment is not yours (`answered`): a reply that came after the
    resolution, or a reviewer that resolved its own thread and then answered in it. In autodev
    mode only the agent's marked reply is yours, from the account or the pull request's author,
    so the owner's unmarked reply is listed too (#987)."""
    return thread["isResolved"] and not answered(thread["last"]["nodes"][0], me, mode, agent)


def account(author: dict | None) -> tuple[str, int] | None:
    """A GraphQL author's node type and integer account ID, which tell accounts apart where a login does
    not: another account can take a login, and a bot's GraphQL login has no `[bot]`. None for a deleted
    account, or a node type the query reads no ID for."""
    if not isinstance(author, dict):
        return None
    kind, number = author.get("__typename"), author.get("databaseId")
    return (kind, number) if isinstance(kind, str) and type(number) is int else None


def owner_account() -> tuple[str, int]:
    """The owner account, which the agent shares (design 5.1): a `User` with `gate.OWNER_ID`, as the broker
    tells it, imported only in autodev mode."""
    _on_path()
    from src.schedules.gate import OWNER_ID

    return "User", OWNER_ID


def answered(last: dict, me: str, mode: str, agent: dict | None = None) -> bool:
    """The comment is yours. In autodev mode the owner shares the account, so it is also marked, and its
    author is told by node type and account ID as the broker tells it, never by login: the owner account,
    or ``agent``, the pull request's author, since a cloud run opens its pull request and writes from an
    account of its own."""
    if mode != AUTODEV:
        return login(last) == me
    author = account(last.get("author"))
    return (thread_check().marked(last.get("body")) and author is not None
            and author in {owner_account(), account(agent)})


def review_bodies(repo: str, number: int, head: str, me: str, mode: str = DEFAULT) -> list[dict]:
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/reviews"))
    return [r for page in pages for r in page
            if r["commit_id"] == head and (mode == AUTODEV or (r.get("user") or {}).get("login") != me)
            and r["body"].strip()]


def show(repo: str, number: int, me: str, resolve_mine: bool, mode: str = DEFAULT) -> int:
    if resolve_mine and mode == AUTODEV:
        raise ValueError("--resolve-mine is not used in autodev mode")
    owner, name = repo.split("/")
    head, nodes, author = threads(owner, name, number, AUTODEV_QUERY if mode == AUTODEV else QUERY)
    open_threads = [t for t in nodes if not t["isResolved"]]
    spoken_after = [t for t in nodes if last_word_not_yours(t, me, mode, author)]
    print(f"#{number} head {head[:7]}: {len(open_threads)} unresolved of {len(nodes)} threads"
          + (f", {len(spoken_after)} resolved with the last word not yours" if spoken_after else ""))
    for t in open_threads:
        first, last = t["first"]["nodes"][0], t["last"]["nodes"][0]
        if resolve_mine and login(last) == me:
            gh("api", "graphql", "-f", f'query=mutation{{resolveReviewThread(input:{{threadId:"{t["id"]}"}}){{thread{{isResolved}}}}}}')
            print(f"  resolved {t['path']}:{t['line']}")
            continue
        state = "answered" if answered(last, me, mode, author) else "UNANSWERED"
        source = f" {trust(graphql_user(first))}" if mode == AUTODEV else ""
        print(f"  {state} {t['path']}:{t['line']} {login(first)} c{first['databaseId']}{source}")
        print("    " + first["body"].replace("\n", " ")[:500])
        if mode == AUTODEV and last["databaseId"] != first["databaseId"]:
            # A trusted bot's reply in a thread the agent or the owner started counts (pr-review, autodev item 3).
            print(f"    last: {login(last)} c{last['databaseId']} {trust(graphql_user(last))}: "
                  + (last.get("body") or "").replace("\n", " ")[:500])
    for t in spoken_after:
        first, last = t["first"]["nodes"][0], t["last"]["nodes"][0]
        source = f" {trust(graphql_user(last))}" if mode == AUTODEV else ""
        print(f"  LAST WORD NOT YOURS {t['path']}:{t['line']} {login(first)} c{first['databaseId']}, "
              f"resolved; last: {login(last)} c{last['databaseId']}{source}")
        print("    " + first["body"].replace("\n", " ")[:300])
    if not resolve_mine:
        for r in review_bodies(repo, number, head, me, mode):
            source = f" {trust(r.get('user'))}" if mode == AUTODEV else ""
            print(f"  REVIEW {(r.get('user') or {}).get('login', 'ghost')} {r['submitted_at']}{source}: "
                  + r["body"].replace("\n", " ")[:800])
    return len(open_threads)


def thread_check():
    """`src.schedules.thread_check`, the rule the broker's `gh.check_complete` shares; it imports only
    the standard library, so the default mode still needs nothing but `gh`."""
    _on_path()
    from src.schedules import thread_check as rule

    return rule


def as_thread(node: dict) -> dict:
    """A thread of `threads` as the rule reads it: its first and its last comment, each once. They are told
    apart by database ID, which GitHub declares nullable, so a comment without an integer one raises
    ValueError rather than count as the other comment or be printed as `cNone`."""
    first, last = node["first"]["nodes"][0], node["last"]["nodes"][0]
    if type(first.get("databaseId")) is not int or type(last.get("databaseId")) is not int:
        raise ValueError(f"a comment of review thread {node['id']} came back without its database ID")
    comments = [first] if last["databaseId"] == first["databaseId"] else [first, last]
    return {"id": node["id"], "isResolved": node["isResolved"], "path": node.get("path"), "line": node.get("line"),
            "comments": comments}


def owners_decision(thread: dict, me: str, agent: dict | None) -> bool:
    """Autodev item 6 lets the agent resolve only a thread an allowlisted bot or the agent itself
    started; any other thread is the owner's to resolve, or to say that it does not block."""
    first = thread["comments"][0]
    return not (trusted(graphql_user(first)) or answered(first, me, AUTODEV, agent))


def exemption(thread: dict) -> str:
    """The `--exempt` form for the thread as the check reads it now: its first and its newest comment."""
    return f"c{thread['comments'][0]['databaseId']}@c{thread['comments'][-1]['databaseId']}"


def check(repo: str, number: int, me: str, mode: str = DEFAULT, exempt: dict[int, int] | None = None) -> int:
    """The thread check (`thread_check.decide`): 0 when the threads allow completion, `BLOCKED` when one
    blocks. Each blocking thread is printed with its reason, an exempt one with what it would block on.
    ``exempt`` maps a thread's first comment to the newest comment the owner saw in it."""
    exempt = exempt or {}
    owner, name = repo.split("/")
    head, nodes, author = threads(owner, name, number, AUTODEV_QUERY if mode == AUTODEV else QUERY)
    listed = [as_thread(node) for node in nodes]
    decision = thread_check().decide(listed, lambda comment: answered(comment, me, mode, author), exempt=exempt)
    counted = f"{len(listed)} thread" + ("" if len(listed) == 1 else "s")
    if decision.passed:
        print(f"#{number} head {head[:7]}: the thread check passes on {counted}"
              + (f", {len(decision.exempt)} exempt" if decision.exempt else ""))
    else:
        print(f"#{number} head {head[:7]}: the thread check fails: {len(decision.blocking)} of {counted} "
              + ("blocks" if len(decision.blocking) == 1 else "block"))
    by_id = {thread["id"]: thread for thread in listed}
    for verdict in decision.blocking:
        hint = ""
        if mode == AUTODEV and owners_decision(by_id[verdict.thread], me, author):
            # A lapsed exemption names the newest comment the owner saw; only the owner names a later one, so
            # the hint offers no value that would pass when rerun, only a placeholder for it.
            exempt_it = ("decides again whether it blocks, since the exemption lapsed "
                         f"(--exempt c{verdict.comment}@c<newest the owner saw>)" if verdict.comment in exempt
                         else f"exempts it (--exempt {exemption(by_id[verdict.thread])})")
            hint = (f"; item 6 leaves it to the owner, who resolves it once the agent's marked reply "
                    f"follows its newest comment, or {exempt_it}")
        print(f"  BLOCKS {verdict.path}:{verdict.line} c{verdict.comment}: {verdict.reason}{hint}")
    for verdict in decision.exempt:
        print(f"  EXEMPT {verdict.path}:{verdict.line} c{verdict.comment}@c{exempt[verdict.comment]}: "
              f"{verdict.reason}")
    for unknown in sorted(set(exempt) - {thread["comments"][0]["databaseId"] for thread in listed}):
        print(f"  EXEMPT c{unknown}@c{exempt[unknown]}: no thread of #{number} starts with this comment")
    return 0 if decision.passed else BLOCKED


def check_command(number: int, mode: str, exempt) -> int:
    """`check` for the repository and account `gh` names. A check that cannot run does not pass."""
    try:
        repo = gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
        me = gh("api", "user", "--jq", ".login").strip()
        return check(repo, number, me, mode, exempt)
    except (OSError, subprocess.CalledProcessError, ValueError, LookupError, TypeError, AttributeError) as error:
        print(f"#{number}: the thread check cannot run, so it does not pass: {type(error).__name__}: {error}",
              file=sys.stderr)
        return UNCHECKED


def exempt_id(text: str) -> tuple[int, int]:
    """An exemption: the thread's first comment and the newest comment the owner saw in it."""
    match = EXEMPT_ID.fullmatch(text.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"{text!r} names no exemption: give the thread's first comment and the newest comment the owner "
            "saw in it as c<first>@c<newest>; the first may also be <ID> or its #discussion_r<ID> link")
    return int(match[1]), int(match[2])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pr", nargs="?", type=int)
    parser.add_argument("--resolve-mine", action="store_true")
    parser.add_argument("--closed", action="store_true", help="scan every merged or closed PR")
    parser.add_argument("--mode", choices=(DEFAULT, AUTODEV), default=DEFAULT,
                        help="autodev: a self-development PR under the owner's account; no --resolve-mine")
    parser.add_argument("--check-complete", action="store_true",
                        help="the thread check of flows/pr-review.md: exit 0 when the threads allow completion, "
                             "1 when one blocks, 2 when the check cannot run")
    parser.add_argument("--exempt", action="append", default=[], type=exempt_id, metavar="c<first>@c<newest>",
                        help="with --check-complete, a thread the owner said does not block: its first comment "
                             "(c<ID>, <ID> or its #discussion_r<ID> link), then @ and the newest comment the "
                             "owner saw in it; exempt only while no later comment waits; repeatable")
    args = parser.parse_args()
    if args.mode == AUTODEV and args.resolve_mine:
        parser.error("--resolve-mine is not used in autodev mode: resolve only the threads of allowlisted bots "
                     "and the agent's own, each after its answer (flows/pr-review.md#autodev-mode)")
    if args.exempt and not args.check_complete:
        parser.error("--exempt is used only with --check-complete")
    if args.check_complete:
        if args.pr is None or args.closed or args.resolve_mine:
            parser.error("--check-complete takes one PR number, without --closed or --resolve-mine")
        sys.exit(check_command(args.pr, args.mode, dict(args.exempt)))
    repo = gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
    me = gh("api", "user", "--jq", ".login").strip()
    if args.closed:
        # The REST list pages through every closed PR; `gh pr list --limit` would cap it.
        pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls?state=closed&per_page=100"))
        numbers = [pr["number"] for page in pages for pr in page]
        owner, name = repo.split("/")
        query = AUTODEV_QUERY if args.mode == AUTODEV else QUERY
        for n in sorted(numbers):
            # A late reply in a resolved thread is outstanding too, so it keeps the PR in the scan;
            # the mode decides whose last word that is, as it does when `show` lists the threads.
            _, nodes, author = threads(owner, name, n, query)
            if any(not t["isResolved"] or last_word_not_yours(t, me, args.mode, author) for t in nodes):
                show(repo, n, me, args.resolve_mine, args.mode)
        return
    if args.pr is None:
        parser.error("give a PR number or --closed")
    show(repo, args.pr, me, args.resolve_mine, args.mode)


if __name__ == "__main__":
    main()

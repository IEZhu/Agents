"""Installed workflow discovery, confinement and fresh instruction delivery."""
import hashlib
import re
from pathlib import Path

import pytest
import yaml

from src.cooperation import quota
from src.flows import FlowCatalog, FlowError, execution_bundle

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog(tmp_path):
    directory = tmp_path / "install" / "flows"
    directory.mkdir(parents=True)
    (directory / "README.md").write_text("# Catalog\n", encoding="utf-8")
    (directory / "docs.md").write_text("# Refresh docs\n\nCheck the target.\n", encoding="utf-8")
    return FlowCatalog(directory)


def test_discovery_and_fresh_revision(catalog):
    entries = catalog.list()
    assert [entry["id"] for entry in entries] == ["docs"]
    flow = catalog.load("flows/docs.md")
    assert entries == [flow.metadata()]
    assert flow.title == "Refresh docs"
    assert flow.revision == hashlib.sha256(flow.content.encode()).hexdigest()
    flow.source_path.write_text("# Changed\n\nNew steps.\n", encoding="utf-8")
    updated = catalog.load("docs.md")
    assert updated.revision != flow.revision
    assert updated.title == "Changed"
    (catalog.directory / "new-flow.md").write_text("# New flow\n", encoding="utf-8")
    assert [entry["id"] for entry in catalog.list()] == ["docs", "new-flow"]


@pytest.mark.parametrize("name", ["../docs", "/tmp/docs.md", "flows/../docs.md",
    "flows/sub/docs.md", "flows\\docs.md", "docs.md.md", "README", "README.md",
    "readme", "readme.md", "", " docs", "docs\x00"])
def test_invalid_names(catalog, name):
    with pytest.raises(FlowError, match="flow_invalid"):
        catalog.load(name)


def test_missing_flow_and_catalog(catalog, tmp_path):
    with pytest.raises(FlowError, match="flow_not_found"):
        catalog.load("missing")
    with pytest.raises(FlowError, match="flows_unavailable"):
        FlowCatalog(tmp_path / "missing").list()


def test_catalog_ignores_non_flow_files(catalog):
    for name in ("docs.md.md", "UPPER.md", "readme.md", "draft.txt"):
        (catalog.directory / name).write_text("# Not a flow\n", encoding="utf-8")
    nested = catalog.directory / "nested"
    nested.mkdir()
    (nested / "hidden.md").write_text("# Nested\n", encoding="utf-8")
    assert [entry["id"] for entry in catalog.list()] == ["docs"]


def test_source_symlink_must_stay_in_catalog(catalog, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    (catalog.directory / "escape.md").symlink_to(outside)
    with pytest.raises(FlowError, match="source escapes"):
        catalog.load("escape")
    (catalog.directory / "alias.md").symlink_to(catalog.directory / "docs.md")
    assert catalog.load("alias").content == catalog.load("docs").content


@pytest.mark.parametrize(("raw", "error"), [(b"", "flow_invalid"),
    (b" \n", "flow_invalid"), (b"\xff", "flow_unreadable"),
    (b"a" * (256 * 1024 + 1), "flow_invalid")],
    ids=["empty", "whitespace", "invalid-utf8", "oversized"])
def test_invalid_content(catalog, raw, error):
    (catalog.directory / "docs.md").write_bytes(raw)
    with pytest.raises(FlowError, match=error):
        catalog.load("docs")


def test_bundle_distinguishes_source_target_and_completion(catalog, tmp_path):
    target = tmp_path / "client"
    target.mkdir()
    # A caller's file cannot override an installed flow with the same name.
    (target / "flows").mkdir()
    (target / "flows" / "docs.md").write_text("# Wrong source\n", encoding="utf-8")
    bundle = execution_bundle(catalog.load("docs"), target, "workspace-id", "no-merge")
    assert bundle["status"] == "needs_execution"
    assert bundle["repo_path"] == str(target)
    assert bundle["workspace_id"] == "workspace-id"
    assert bundle["request"] == "no-merge"
    assert bundle["content"] == catalog.load("docs").content
    assert bundle["flow"]["source_path"].startswith(str(catalog.directory))
    assert "has not executed" in bundle["instruction"]


def test_shipped_catalog_is_loadable():
    entries = FlowCatalog().list()
    assert {entry["id"] for entry in entries} >= {"documentation-refresh", "pr-review", "pr-queue"}


def test_pr_review_reads_the_merge_gating_from_more_than_one_endpoint():
    """A session read classic protection alone and reported a gated branch as ungated."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("gh api --paginate repos/OWNER/REPO/rulesets",
                   "`Branch not protected`",
                   "gh pr view N --json reviewDecision",
                   "can be `MERGEABLE` and `BLOCKED` at the same time",
                   # One page of rulesets, and an omitted bypass list, each read as
                   # an absence of gating.
                   "returns 30 rulesets at a time",
                   "omits `bypass_actors` for a caller without write access",
                   # The REST request answers 200 and queues nothing for this bot.
                   "answers 200 for this bot and registers nothing",
                   "requestCopilotCodeReview(input:{",
                   "no bot node id and so no earlier Copilot review to take one from",
                   "A registered reviewer is still not a review.",
                   "takes `reviewEffort`, whose values are `LITE`, `BALANCED`, `MAX` and `AUTO`",
                   # Two requests were spent on heads CodeRabbit had already picked up.
                   # CodeRabbit can report its run as a commit status instead of a check run (#1030).
                   "Read the head's own check runs and commit statuses before asking it for anything "
                   "(`gh api repos/OWNER/REPO/commits/<sha>/check-runs` and "
                   "`gh api repos/OWNER/REPO/commits/<sha>/statuses`).",
                   "What suppresses a request is a run still going or a completed review of that head",
                   "a rate-limited, paused or skipped status is a run of a kind and not a review"):
        assert phrase in review, phrase
    assert "on GitLab read that flow's own paragraph on the equivalents" in review


def test_pr_review_looks_for_concurrent_sessions_without_requiring_the_coordinator():
    """A closing audit found a peer editing the same file; the roster that should have shown it was empty."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("Where the Agents-Core coordinator is available, register bounded scope",
                   "`cooperation_read` on the `repository_id` that registration returns",
                   # The coordinator is optional, so the step cannot gate the git checks.
                   "The coordinator is optional, so this step must not become a prerequisite.",
                   # Registration is not an agreement, and an informal exchange is not one either.
                   "Registration reserves nothing.",
                   "a persisted agreement through `cooperation_apply` and compatible resource claims",
                   "An informal exchange of messages does not satisfy that",
                   # Two open pull requests from separate worktrees cannot see each other's edits.
                   "another session's open pull request edits a file this one edits from its own worktree",
                   "record the agreed merge order and who rebases in it, not only in session messages",
                   "answers `store_unavailable`, report the unavailable coordinator and continue",
                   # An empty roster is not an absence of peers.
                   "Never read a missing roster as evidence that nobody else is active.",
                   "It lists who registered, not who pushed",
                   # A clean push is not concurrency protection in a shared checkout.
                   "what catches that depends on where it writes",
                   "its commit is already on this HEAD so the push still fast-forwards",
                   "Do not read a clean push as concurrency protection",
                   "A roster holding only `cancelled` or `suspect` participants proves nothing either",
                   "check the client's own list of live sessions in the same project as a second signal"):
        assert phrase in review, phrase


def test_coderabbit_reviews_a_pull_request_by_itself_only_when_it_opens():
    """Every push started a CodeRabbit review, and 117 of them in seven days left one review an hour."""
    config = yaml.safe_load((REPO_ROOT / ".coderabbit.yaml").read_text(encoding="utf-8"))
    auto_review = config["reviews"]["auto_review"]
    assert auto_review["auto_incremental_review"] is False
    # The base list and the merge with the web settings stay as they were.
    assert auto_review["base_branches"] == ["^dev$"]
    assert config["inheritance"] is True


def test_pr_review_asks_coderabbit_once_per_round_after_the_push():
    """Every push started a CodeRabbit review: 117 in seven days, about 4.9 per merged pull request."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("**A push starts no CodeRabbit pass.**",
                   "sets `reviews.auto_review.auto_incremental_review` to `false`, so CodeRabbit reviews "
                   "a pull request by itself only when it opens or leaves draft",
                   "the round's fixes go out in one push",
                   "then the session holding CodeRabbit's `external_quota` claim",
                   "posts one `@coderabbitai review` comment on the pull request, which reviews the commits "
                   "since CodeRabbit's last review",
                   # A full review spends the same allowance on files already reviewed.
                   "Never post `@coderabbitai full review`",
                   # A head that predates the setting still has a pass on every push.
                   "still gets a pass on every push",
                   "(`git show <head>:.coderabbit.yaml`)",
                   "A push to a head with the setting starts nothing, so each round's head needs its one "
                   "explicit request",
                   "Updating the branch from a target that carries the file does not by itself bring a "
                   "review of the new head",
                   # A round CodeRabbit cannot review now does not wait for it. The rate-limit row,
                   # the pause rules and autodev item 5 ask once more after every pause, so this does
                   # too: two paused requests in one round must not leave the head unaskable.
                   "CodeRabbit is asked at most once per round, and once more after each pause that answered "
                   "one of its requests has passed, while the head still has no review; the head's first "
                   "unanswered request, as [Claim a reviewer's allowance]"
                   "(#claim-a-reviewers-allowance-before-spending-it) item 5 defines it, allows one more.",
                   # The whole trigger list, so a condition added to it fails the pin. A request CodeRabbit
                   # never answered held the key for good; after a second one the round goes on without it.
                   "A round whose request cannot go out, because another session holds CodeRabbit's key or a "
                   "pause is ahead, or whose request was answered with a pause, or whose second request went "
                   "unanswered too, does not wait for CodeRabbit: the local independent review covers that round.",
                   "it does not stand in for CodeRabbit's review of the final head, which a merge still needs",
                   # Step 4 asks after the round's one push.
                   # A rate-limited or paused run of the head is finished, yet it is no review. Each phrase
                   # runs past its last word, so a condition appended to it ("or skipped") fails the pin.
                   "post one `@coderabbitai review` comment when CodeRabbit is not paused and no run of this "
                   "head is going or has completed a review, and re-request Copilot when the integration is "
                   "available",
                   "request one as for any other round when no run of that head is going or has completed a "
                   "review. |",
                   # Step 4 item 7's whole trigger list, so a reason added to it fails the pin.
                   "A reviewer whose key another session holds, or whose pause is ahead, is not asked this round, "
                   "and for CodeRabbit the local independent review of "
                   "[step 3](#3-obtain-reviews-for-the-current-head) covers the round instead."):
        assert phrase in review, phrase
    for gone in ("CodeRabbit normally reviews subsequent pushes automatically",
                 "A push inside an open window is reviewed without any request.",
                 "is reviewed automatically after its next push",
                 "once more after a pause that answered the request has passed"):
        assert gone not in review, gone


def test_pr_review_claims_a_reviewer_allowance_before_it_is_spent():
    """A pass that started by itself spent an allowance that no claim covered."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("**Acquire before an explicit request or re-request, and before a pass that starts "
                   "by itself.**",
                   # The request spends CodeRabbit's allowance now, not the push.
                   "CodeRabbit's allowance is spent by the one `@coderabbitai review` that follows a "
                   "round's push, not by the push",
                   # The passes that still start by themselves; a draft opening is not one of them.
                   "CodeRabbit's opening review when this flow opens the pull request or marks a draft ready "
                   "(opening a draft starts none, so acquire before marking it ready, not before opening it), "
                   "and the pass of a push to a head without that setting",
                   # A pass that never appears does not hold the key for good.
                   "A claim held for a pass, after an opening as after a push, waits a few minutes at most: "
                   "when no run of that head appears in that time, the pass did not start, so release the "
                   "claim without a `consumed` record and, once this session holds no claim, request that "
                   "reviewer's review of the head once, as item 1 says.",
                   # A request nobody answers does not hold the key for good either.
                   "A claim held for a request waits a few minutes at most as well: when neither a reply to the "
                   "request nor a run of the head appears in that time, the request went unanswered, so release "
                   "the claim without a `consumed` record, record the request as unanswered in the working record, "
                   "and allow the head one more request, under a new `acquire` once this session holds no claim, "
                   "and none after a second unanswered one ([step 3](#3-obtain-reviews-for-the-current-head)).",
                   "hold each key whose pass is still to come as item 5 holds a claim taken before a push, "
                   "and publish the pass it starts as consumed (item 6).",
                   "A pass that starts by itself, on the opening of a pull request or on a push to a head "
                   "without the setting, cannot be held back once it is triggered, so claim the allowance "
                   "before that",
                   "### Claim a reviewer's allowance before spending it",
                   # An accepted request spends the allowance as an automatic pass does.
                   "**Publish a spent allowance as consumed.**",
                   "an explicit request the reviewer accepted spends it too",
                   "under the claim taken before it (item 1) rather than a claim taken after the fact",
                   "A request the reviewer accepted is published as consumed (item 6) before its claim is "
                   "released.",
                   # The branch update of step 1 still claims when its push starts a pass.
                   "When the pull request is already open and this push starts a reviewer's automatic pass, "
                   "as it does for CodeRabbit only on a head whose `.coderabbit.yaml` leaves its reviews of "
                   "later pushes on",
                   "wherever this flow pushes: updating the branch in",
                   "or pushing a round's fixes in",
                   # A claim taken before a push outlives another reviewer's pause.
                   "A claim taken before a push stays held until that reviewer's automatic pass "
                   "has appeared (item 6), even when another reviewer's pause is already published",
                   # A rejected push starts no pass, so its claim must not wait for one.
                   "That wait applies only to a push the remote accepted: a push that git reports "
                   "as rejected, by the lease, by branch protection or otherwise, starts no pass of its "
                   "own, so the session releases that claim.",
                   "When the outcome is unclear, for example because the command ended without an "
                   "answer, it keeps the claim until the outcome is established."):
        assert phrase in review, phrase
    # Every push no longer spends CodeRabbit's allowance, so no step claims it for that reason.
    for gone in ("A push to the head of an open pull request spends the allowance of every reviewer",
                 "because the push starts their automatic passes",
                 "Make the request under the claim taken before the push in item 4"):
        assert gone not in review, gone


def test_pr_review_makes_one_acquire_per_round():
    """A head without the setting claimed CodeRabbit before the push, then a second acquire for Copilot
    met the coordinator's claim_conflict, which src/cooperation/service.py raises while a claim is held."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("because a claim set is all-or-none and the coordinator refuses a second `acquire` with "
                   "`claim_conflict` while this session holds any claim",
                   "When such a pass starts, make the round's `acquire` before the opening or the push, naming "
                   "the reviewers whose pass it starts and every reviewer the round then asks",
                   "and send those requests under it",
                   # Run on to the sentence's end, so a second moment for the acquire fails the pin.
                   "Only when no reviewer runs on the push does the `acquire` wait until after it, right before "
                   "the round's requests, the `@coderabbitai review` among them.",
                   # A refusal takes nothing, so the round goes on with one new acquire.
                   "A refused `acquire` takes no claim at all, so continuing means one new `acquire` of the "
                   "other reviewers' keys without that one.",
                   # A pass that starts by itself spends the held allowance anyway: the action that starts it
                   # waits a bounded time for the key, or goes ahead and says the pass ran without the claim.
                   "Leaving the key out does not keep that reviewer out of an action that starts its pass by "
                   "itself, which spends the allowance whether its key is claimed or not: opening the pull "
                   "request, marking a draft ready, or a push to a head without the setting of "
                   "[step 3](#3-obtain-reviews-for-the-current-head).",
                   "Hold such an action for a few minutes at most, reading the key with a `cooperation_read` whose "
                   "`quota_keys` name it until no live claim holds it, then make the round's `acquire` again with "
                   "every key.",
                   "When the key is still held by then, or the action cannot wait, take it under the other "
                   "reviewers' keys only, and record in the working record and the final report that the pass "
                   "ran without the claim.",
                   "Beyond that bounded hold, do not wait on another session's claim in a loop.",
                   # Copilot's key in the push's acquire waits for its request, not for a pass, and for
                   # nothing else: the pin runs on to the sentence's end.
                   "waits for no pass: it is released once that request is settled, as above, or with the other "
                   "keys when the push was rejected.",
                   # Step 4 item 4 and item 7, and step 1 item 3, say the same.
                   "make the round's one `acquire` right before the push, naming that reviewer and every "
                   "reviewer item 7 will ask",
                   "When it starts none, acquire nothing before the push.",
                   "That is the `acquire` of item 4 when the push started a reviewer's pass; only when it "
                   "started none, make it now, naming every reviewer you ask.",
                   "make one `acquire` naming that reviewer and every reviewer item 4 will then ask for the "
                   "new head",
                   "Claim its allowance first, in the round's one `acquire`,"):
        assert phrase in review, phrase
    for gone in ("acquire its key right before that request",
                 "ask for the round's reviews under one `acquire` made then for every reviewer you ask",
                 "claim that reviewer's allowance right before the push",
                 "Acquire those keys before the opening or the push, hold them as item 5 holds"):
        assert gone not in review, gone


def test_pr_review_coordinates_a_shared_review_window():
    """Two sessions waited for one review window, and the one waiting for the later published time lost it."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("**Tell the other session before a shared window opens.**",
                   "message that participant with `cooperation_send` before the window opens, naming "
                   "the key, the next free time and both pull requests",
                   "the pull request with no review from that reviewer yet, otherwise the one whose "
                   "pause has the earlier `observed_at`",
                   # The suggestion is a courtesy; the claim still decides.
                   "The suggestion binds nobody: the key decides, and whoever acquires it first spends "
                   "the window under item 1.",
                   # Different published times: the earliest one decides when to ask.
                   "send the message before the earliest: a participant acting on it takes the window "
                   "from one waiting for a later time",
                   # The next holder can only see a spent window that was published.
                   "Whoever spends the window, with a request the reviewer accepted or a push whose "
                   "automatic pass started, publishes a `consumed` observation for that key",
                   # A refusal for the allowance is a pause, never a spent window.
                   "a request or pass the reviewer refused for its allowance stays a `paused` observation",
                   # A consumed observation has no time for item 2 to wait on.
                   "a `consumed` observation newer than the pause both sessions waited for means that "
                   "window is spent, although it carries no next free time",
                   "send no request to that reviewer, release the claim without spending it",
                   # The consumed observation must exist before the key is free again.
                   "publishes a `consumed` observation for that key before releasing it at the "
                   "point item 5 names",
                   # Item 5 holds an explicit request's claim until the reviewer answered it,
                   # read from each reviewer's own evidence rather than a check run alone.
                   "its explicit request was answered, accepted or refused, as the reviewer's own "
                   "response shows when read as the matcher above reads that reviewer",
                   "for Copilot the review request the `requestCopilotCodeReview` mutation returns",
                   # The suppression lasts one round, not for good.
                   "In the same round, a `consumed` observation newer than the pause",
                   "The next round asks again as items 2 and 5 say"):
        assert phrase in review, phrase
    # The agreement lifecycle this item once required is gone.
    assert "acknowledged by both participants" not in review


def test_pr_review_enumerates_the_cases_of_a_concurrent_rule():
    """One paragraph for two sessions took 11 heads: its outcomes and peer actions were never listed."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("A rule that several sessions or processes act on at the same time, in prose or in code, "
                   "needs one more pass in that review.",
                   "List every way each of its steps can end, a refusal, an error and no answer included, "
                   "and everything another participant can do between two steps",
                   "Check the rule against each entry.",
                   "propose a simpler rule instead of adding the clauses"):
        assert phrase in review, phrase


def test_pr_review_reads_an_allowance_with_quota_keys():
    """#697: the allowance read is the narrow one, never the whole roster."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("read the published observations for that key from a `cooperation_read` with "
                   "`quota_keys` naming it",
                   "follow `next_snapshot_offset` until it is null",
                   # A mail call can revive a claim between two pages at one revision, so
                   # the claims are not paged (Copilot and CodeRabbit, round 3 of #924).
                   "all of them on every page with `live` saying whether each still excludes other sessions",
                   # A later page read at a fresh time can drop an expired publisher and shift a
                   # live pause onto a page already read (CodeRabbit on #924).
                   "sending the first page's `snapshot_time` with every later page",
                   "starting again from the first page when the `revision` or the `service_epoch` changes",
                   "An answer that shows nobody but you says only that nobody else used that exact key",
                   "read any published observation from the participants with a `cooperation_read` "
                   "whose `quota_keys` name the key",
                   "When a `cooperation_read` with `quota_keys` naming the key shows another participant "
                   "with a published pause on it",
                   "read your own record with a `cooperation_read` whose `participant_ids` name only you"):
        assert phrase in review, phrase


def test_pr_review_states_the_owners_merge_rule():
    """The cycle could end, and the pull request merge, with no bot review of the final head."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    start = review.index("## 5. Merge when ready")
    merge = review[start:review.index("## 6. Report the outcome", start)]
    for phrase in ("**The owner's merge rule: no merge without a CodeRabbit review of the final head and one "
                   "second independent review.**",
                   # Past `success` in both forms, so a second accepted conclusion fails the pin. A review
                   # CodeRabbit reports as a commit status counts too, with its output covering the head (#1030).
                   "CodeRabbit's review is its `CodeRabbit` check run on that head concluded `success`, or its "
                   "commit status for that head in the state `success` "
                   "([step 3](#3-obtain-reviews-for-the-current-head)), read under "
                   "[Verify completion evidence](#verify-completion-evidence), which also requires its completed "
                   "review output to cover that head, with its findings handled.",
                   # A skipped or paused run is a run of a kind, never a review.
                   "Only that is a review: a check run that concluded otherwise, such as a skipped or paused "
                   "one on the head, or a commit status in another state, is not.",
                   # The measurement was of check runs, so it says so.
                   "every check run that concluded `success` was a finished review",
                   # A platform with neither form still has CodeRabbit's completed review of the head.
                   "On a platform that gives CodeRabbit neither a check run nor a commit status, its completed "
                   "review of that head, read under the same section, is the review.",
                   "`Review paused`, `Review skipped` and `No files to review` concluded `skipped`",
                   # Gemini Code Assist joined on the owner's decision of 2026-12-23.
                   "The second review is Copilot's completed review, Gemini Code Assist's completed review (its "
                   "`gemini-code-assist` bot, a reviewer the owner added on 2026-12-23), or a contract-validated "
                   "review by a model of another family than the one that wrote the change, recorded with its "
                   "`contract_revision`",
                   # On to the reason, so another kind of later commit appended to the list fails the pin.
                   "one of an earlier head still counts when every later commit only fixes review findings or "
                   "brings in the target branch unchanged, because CodeRabbit's review of the final head covers "
                   "those commits.",
                   "While either review is missing, do not merge: report which one, and its earliest next "
                   "attempt. A `no-merge` run makes the same check",
                   "on a model of another family when it is the second review"):
        assert phrase in merge, phrase
    # A cycle that ends without CodeRabbit no longer leads to a merge.
    for phrase in ("A cycle that ends without CodeRabbit's review of the final head does not meet the "
                   "[merge conditions](#5-merge-when-ready)",
                   "They still need CodeRabbit's review of the final head and a second independent review, so "
                   "such a pull request waits for those rather than merging, and is a blocker for the owner's "
                   "decision when no request can bring CodeRabbit's review."):
        assert phrase in review, phrase
    assert "A `no-merge` run skips this check" not in review


def test_pr_review_states_one_rule_for_the_local_review_of_a_round():
    """Step 3 gave every round CodeRabbit could not take a fresh local review, while step 5 gave fixes
    for a contract-validated review's findings the session's own review, and the triage never counted
    the rounds the local review covered."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("One rule holds here and in step 5: a round whose changes only fix findings of a "
                   "contract-validated review, a local one or the second review, gets the session's own review "
                   "instead of another contract-validated one.",
                   "A round the local review covers counts toward the third-round triage of "
                   "[Keep the cycle converging](#keep-the-cycle-converging) like one a bot reviewed.",
                   "a round whose changes only fix findings of a contract-validated review gets the session's own "
                   "review, not another contract-validated one ([step 3](#3-obtain-reviews-for-the-current-head))",
                   "each head with a completed bot review is one, and so is each head the local independent "
                   "review of [step 3](#3-obtain-reviews-for-the-current-head) covered in CodeRabbit's place."):
        assert phrase in review, phrase
    assert "fixes for them get the session's own review, not another subagent round" not in review


def test_pr_review_routes_and_records_the_second_review_by_family():
    """The second review had to come from another family, yet the flow named no way to start one and
    recorded no model, so a worker of the writer's own family could pass for it."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("recorded with its `contract_revision`, the `result_sha256` that `validate_subagent_result` "
                   "returned, the model the worker ran on and the model that wrote the change, in the working "
                   "record and the final report",
                   "A worker of the writer's family is not the second review, however it was prepared and "
                   "validated.",
                   # The route in this tree: autodev's worker service reviews on Codex by default.
                   "an autodev run's worker service runs [code-review-pass](code-review-pass.md) on Codex by "
                   "default",
                   "so an attempt that fell back to the writer's family is not the second review",
                   # The route waits only for a reviewer the owner's rule names.
                   "Where no worker of another family than the writer's can be started, the session asks the "
                   "owner for the second review, or waits for a review from Copilot or Gemini Code Assist; Gemini "
                   "Code Assist reviews a pull request when it opens and, on a later head, once a `/gemini review` "
                   "comment asks it, at most once per round. Require",
                   # The report carries both models.
                   "with the `contract_revision`, `result_sha256`, worker's model and writer's model of a "
                   "contract-validated one, or which of them is missing"):
        assert phrase in review, phrase
    assert "another bot of another family that the owner configured as a second reviewer" not in review


def test_pr_review_blocks_a_final_head_no_request_can_bring_a_coderabbit_review_to():
    """A final head whose CodeRabbit run concluded skipped with no files to review, or a CodeRabbit that is
    explicitly unavailable, has no next attempt, so waiting for it never ends and autodev called it complete."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    start = review.index("## 5. Merge when ready")
    merge = review[start:review.index("## 6. Report the outcome", start)]
    for phrase in ("A missing CodeRabbit review that no request can bring has no next attempt: a run of the "
                   "final head that concluded `skipped` for a reason a request does not change, such as "
                   "`No files to review` on a diff of files CodeRabbit leaves out",
                   "or a CodeRabbit that is explicitly unavailable.",
                   "Report it as a blocker for the owner's decision, with that run or that evidence, never as "
                   "waiting for a review and never as ready."):
        assert phrase in merge, phrase
    assert ("report the pull request as waiting for that review, with CodeRabbit's next attempt time, or as "
            "blocked for the owner's decision when no request can bring it, as step 5 says.") in review
    autodev = review[review.index("## Autodev mode"):]
    assert ("unless the final head lacks a CodeRabbit review that no request can bring "
            "([step 5](#5-merge-when-ready)): a run of it that concluded `skipped` for a reason a request does "
            "not change, or an explicitly unavailable CodeRabbit, ends `review_status: blocked` with that "
            "reason, for the owner's decision, never `complete` or `complete_with_followups`.") in autodev


def test_pr_review_autodev_blocks_a_final_head_no_second_review_covers():
    """Autodev checked only CodeRabbit's half of the owner's rule: with no Copilot review of the opening head and
    every code-review-pass attempt fallen back to the family that wrote the change, the run still ended complete
    and its result named no missing review."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    # A quota response is a Copilot review object too, so only a completed one counts, as step 5 says.
    assert ("The second review of the owner's merge rule gates the same way: when neither a completed Copilot "
            "or Gemini Code Assist review nor an accepted [code-review-pass](code-review-pass.md) attempt whose `client_applied` in "
            "`{state_copy}/worker-log.json` is a client of another family than the stages that wrote the change "
            "covers the final head, itself or as step 5 lets a review of an earlier head count, the run ends "
            "`review_status: blocked` with that missing review as the reason, for the owner, never `complete` or "
            "`complete_with_followups`.") in autodev


def test_pr_review_autodev_blocks_at_the_round_limit_while_a_required_review_is_missing():
    """CodeRabbit on #1030: at the bot-round limit item 8 reported complete_with_followups, which item 10
    forbids while a required review is missing, and the gate resumes no run at the limit, so the owner who
    brought the missing review could not finish the pull request through autodev."""
    from datetime import datetime, timezone

    from src.schedules import gate
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    for phrase in ("A review that the owner's merge rule requires and that the final head still lacks at the limit, "
                   "CodeRabbit's or the second one of item 10, ends the run the same way: `review_status: blocked` "
                   "with that missing review as the reason, never `complete_with_followups`.",
                   "The gate resumes no run once the limit is reached, not even one the owner requests "
                   "([gate rule 1](autodev-gate.md#rules)), so the owner continues the pull request interactively "
                   "from there ([autodev](autodev.md#run-it-interactively))."):
        assert phrase in autodev, phrase
    # The gate behaves as the flow says: at the limit a requested resume waits, below it the same request resumes.
    head = "b" * 40
    pull = {"number": 7, "state": "open", "labels": [{"name": "autodev"}],
            "head": {"ref": "claude/autodev-1-fix", "sha": head, "repo": {"full_name": "OWNER/REPO"}}}

    def decide(rounds):
        state = ('<!-- autodev -->\n<!-- autodev:state {"head": "%s", "next_attempt": null, "rounds": %d, '
                 '"review_status": "blocked", "findings": []} -->' % (head, rounds))
        snapshot = {"repository": "OWNER/REPO", "pulls": [pull], "pull_details": {"7": pull},
                    "issue_comments": {"7": [{"id": 11, "body": state}]}, "reviews": {"7": []},
                    "review_comments": {"7": []}}
        return gate.gate(snapshot, [11], max_bot_rounds=3, now=datetime(2026, 12, 23, tzinfo=timezone.utc), pr=7)

    limit = decide(3)
    assert limit.decision == "wait" and "bot-round limit (3) is exhausted" in limit.reason
    assert decide(2).decision == "resume"


def test_pr_review_autodev_asks_a_resumed_runs_worker_service_for_the_second_review():
    """CodeRabbit on #1030: a resumed run opens a fresh worker service, so its worker log no longer held the
    code-review-pass of another family that the run before it had accepted for the same head, and with no
    Copilot review it reported the second review missing although one existed."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    # On to each sentence's end, so another source of the review or another way out fails the pin.
    for phrase in ("A run the gate resumed opens a fresh worker service, whose `{state_copy}/worker-log.json` lists "
                   "no attempt of an earlier run, so before such a run reports the second review missing it asks its "
                   "own worker service for a fresh code-review-pass of the final head, as item 1 requests a review "
                   "(the handover bundle, then `{worker_cmd} review` and `{worker_cmd} wait`), decides that pass's "
                   "findings as item 1 says, and counts it only when its `client_applied` is a client of another "
                   "family than the stages that wrote the change.",
                   "When the stage has no `{worker_cmd}`, that pass falls back to the writer's family, or the worker "
                   "service refuses it or it fails, the run ends `review_status: blocked` naming the missing review, "
                   "as above."):
        assert phrase in autodev, phrase


def test_other_surfaces_no_longer_say_a_push_starts_a_coderabbit_review():
    """The issue flows, the queue and the playbook said that a push started the bots' reviews."""
    catalog = FlowCatalog()
    texts = {name: " ".join(catalog.load(name).content.split())
             for name in ("issue-agent", "issue-implementation", "pr-queue")}
    texts["playbook"] = " ".join((REPO_ROOT / "docs" / "session-playbook.md").read_text(encoding="utf-8").split())
    for name in ("issue-agent", "issue-implementation"):
        assert "because each pushed head is a new review round" in texts[name], name
        assert "each push starts the bots' reviews" not in texts[name], name
    assert "what stacking costs is that opening review" in texts["pr-queue"]
    # The playbook names the head's setting, since a head without it still gets a pass on every push.
    for phrase in ("On a head whose `.coderabbit.yaml` turns off CodeRabbit's reviews of later pushes, a later push "
                   "starts no CodeRabbit review: after that push,",
                   "A head without that setting still gets a pass on every push, so "
                   "[obtain reviews](../flows/pr-review.md#3-obtain-reviews-for-the-current-head) reads the head's "
                   "file before asking."):
        assert phrase in texts["playbook"], phrase
    assert "the fixes once. A later push starts no CodeRabbit review" not in texts["playbook"]
    assert "CodeRabbit normally reviews later pushes" not in texts["playbook"]


def test_issue_implementation_asks_for_reviews_after_a_push_to_an_open_pull_request():
    """Step 6 only confirmed that reviews started, which a push to a pull request already open no longer does."""
    implementation = " ".join(FlowCatalog().load("issue-implementation").content.split())
    for phrase in ("2. Confirm reviews started for the current remote head. Opening the pull request starts them; "
                   "after a push to a pull request that was already open, as on a continued branch, ask for them "
                   "as [pr-review](pr-review.md#4-resolve-findings-and-repeat) step 4, item 7 says, because such a "
                   "push starts no CodeRabbit review where `.coderabbit.yaml` turns off its reviews of later "
                   "pushes.",
                   "Wait with bounded waits and backoff while an available bot is queued, running or not yet "
                   "visible."):
        assert phrase in implementation, phrase


#: The matcher table names a reviewer the way people do; quota.py keys it by its slug.
_MATCHER_BOTS = {"CodeRabbit": "coderabbitai", "Copilot": "copilot"}


def _pr_review_matcher_rows():
    """The rows of the matcher table under "Quota, rate limits and errors", keyed by its header."""
    review = FlowCatalog().load("pr-review").content
    section = review.split("\n### Quota, rate limits and errors\n", 1)[1].split("\n### ", 1)[0]
    header, *rows = ([cell.strip() for cell in line.strip().strip("|").split("|")]
                     for line in section.splitlines() if line.startswith("| "))
    assert header == ["Bot", "Evidence", "Meaning", "Next action"]
    assert all(len(row) == len(header) for row in rows)
    return [dict(zip(header, row)) for row in rows]


def _quoted(cell):
    """The wordings a cell quotes, with the placeholder N read as a number."""
    return [re.sub(r"\bN\b", "23", quote) for quote in re.findall(r'"([^"]+)"', cell)]


def test_pr_review_matcher_table_agrees_with_the_machine_rows():
    """#1068: quota.py matched a second Copilot wording and left out a lower-effort offer; this table knew neither."""
    rows = _pr_review_matcher_rows()
    for rule in quota.WAIT_RULES:
        own = [row for row in rows if rule.reviewer is None or _MATCHER_BOTS.get(row["Bot"]) == rule.reviewer]
        # A session without quota.observed_pause follows the table, so each machine row has a row there.
        assert any(rule.wait(quote) for row in own for cell in row.values() for quote in _quoted(cell)), rule.rule_id
        if rule.fixed_seconds is None:
            continue
        # A fixed reset is knowledge of wordings: its rows quote every wording the rule
        # matches and none it misses, and they state the same reset.
        fixed = [row for row in own if any(rule.wait(quote) for quote in _quoted(row["Evidence"]))]
        refusals = [quote for row in fixed for quote in _quoted(row["Evidence"])]
        assert all(rule.wait(quote) for quote in refusals), rule.rule_id
        for wording in rule.pattern.split("|"):
            assert any(wording in quote for quote in refusals), (rule.rule_id, wording)
        assert all(f"{rule.fixed_seconds / 3600:g} hours" in row["Next action"] for row in fixed), rule.rule_id
        # What a row of the same reviewer sends to the default backoff, the rule leaves out
        # after any of its wordings, and what the rule leaves out has such a row.
        defaults = [row for row in own if "`quota.DEFAULT_BACKOFF_SECONDS`" in row["Next action"]]
        left_out = [quote for row in defaults for quote in _quoted(row["Evidence"])]
        for quote in left_out:
            assert all(rule.wait(f"{refusal} {quote}") is None for refusal in refusals), (rule.rule_id, quote)
        if rule.exclude is not None:
            assert any(re.search(rule.exclude, quote, re.IGNORECASE) for quote in left_out), rule.rule_id


def test_pr_review_hands_ci_to_the_host_monitor_and_reads_the_review_summary():
    """#614: CI was polled by hand beside an unoffered host monitor, and a clean list hid a race."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in ("offer that monitor to the user as soon as the pull request is open",
                   "switch it on only when they agree",
                   "do not start the helper or poll check runs for the same head",
                   "keep a watcher of your own only for what the monitor does not report",
                   "Read a review's whole body before counting it as clean.",
                   'says "No open issues", which counts inline threads only',
                   "A problem named only in the summary is a finding"):
        assert phrase in review, phrase


def test_pr_review_autodev_reads_the_gating_before_a_state_comment_states_mergeability():
    """Report #844: a state comment stated mergeability from mergeable_state before the gating read."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    for phrase in ("A session that writes the state comment itself, as an interactive run does, runs "
                   "[step 1](#1-establish-the-current-state)'s gating read, `claim_lookup` first, before "
                   "that comment or the description says anything about mergeability",
                   "`mergeable_state` alone does not say which approvals and checks gate the base branch"):
        assert phrase in autodev, phrase


def test_pr_review_autodev_requests_coderabbit_after_each_push():
    """A push to a head with the setting starts no CodeRabbit pass, so a run that only pushed would wait for
    nothing. It asked only after its own push, so a head an earlier run or a person pushed got no request.
    Autodev heads are cut from main, whose file lacked the setting, so every push there still started a pass,
    and a request read before that pass showed went out beside it."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    for phrase in ("What a push does depends on the head's own `.coderabbit.yaml`, as in "
                   "[step 3](#3-obtain-reviews-for-the-current-head): read it with "
                   "`git show <head>:.coderabbit.yaml` in `{worktree}`.",
                   "On a head that sets `reviews.auto_review.auto_incremental_review` to `false`, a push starts no "
                   "CodeRabbit pass and only opening the pull request does; on a head without that setting, every "
                   "push starts one as well.",
                   "Autodev heads lack the setting until it reaches `main`: each branch is cut from `main`, and a "
                   "run cannot change that file, a control path, so read the file rather than assume either case.",
                   # Without the setting the push's own pass comes first, so the read waits for it.
                   "On a head without the setting, read its check runs and its commit status for this no sooner "
                   "than a few minutes after its arrival: until then the push's own pass may not show yet, a request "
                   "beside it would be redundant, and the head waits for that pass (item 9).",
                   # The trigger is the head, not this run's push, and only a review of it stops the request: a
                   # skipped or rate-limited run can end as `success` too (CodeRabbit on #1143). A push's pass
                   # stopped by the rate limit leaves no request to hold the next one back, so the pause is in
                   # the trigger itself.
                   "Ask on the head, not only after your own push: whenever the current head has no CodeRabbit "
                   "run queued or in progress and no review output of CodeRabbit's that covers it, no CodeRabbit "
                   "pause is ahead and no earlier request counts for it, ask CodeRabbit for that head once, "
                   "with the exact comment "
                   "`@coderabbitai review` (`{gh_cmd} comment`, without the marker), never "
                   "`@coderabbitai full review`.",
                   "That covers a head this run pushed, one an earlier run pushed without asking, and one "
                   "someone else pushed.",
                   # A push's own pass can meet the rate limit as a request does.
                   "apply: a request answered with a rate limit, or a push's pass that met one, is a pause that "
                   "ends the session as item 9 says, and the resumed run asks again once the pause has passed if "
                   "the head still has no CodeRabbit review, although a request that pause answered counts for it.",
                   "On a head with the setting of item 5 a push alone gives CodeRabbit nothing to run, so the head "
                   "waits for it only after a request that counts for that head under item 5, until a CodeRabbit "
                   "run of the head, its check run or its commit status as item 5 reads them, shows; a head "
                   "without the setting also waits for the pass its push starts, from the push until item 5's "
                   "read a few minutes later finds that pass or asks for one.",
                   # Once a run of the head has shown, only its own state keeps the head waiting: a request
                   # a skipped run answered leaves nothing to wait for, and item 10 decides.
                   "When the current head waits for a bot review (a request or a push whose run has not shown yet, "
                   "or a review queued, running or paused), end the session with `review_status: waiting_bots`",
                   # The broker still accepts both commands; the flow sends one.
                   "this flow sends only the first (item 5)"):
        assert phrase in autodev, phrase
    for gone in ("Request CodeRabbit with the exact comment",
                 "After each push to the open pull request, ask CodeRabbit for that head once",
                 # Both assumed every head has the setting.
                 "A push starts no CodeRabbit pass ([step 3](#3-obtain-reviews-for-the-current-head)); only "
                 "opening the pull request does.",
                 "A push alone gives CodeRabbit nothing to run, so a head waits"):
        assert gone not in autodev, gone


def test_pr_review_autodev_counts_a_request_by_the_heads_arrival_and_bounds_the_wait():
    """A request counted for a head when it was newer than the head commit, yet a commit's date is not when the
    head reached the pull request: a head pushed after the request for the one before it got no request, and
    every resumed run found the same comment and waited again. A request CodeRabbit never answered looped the
    same way, since the gate resumes a waiting run until its rounds run out and no review raises them."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    for phrase in ("An earlier `@coderabbitai review` comment among the pull request's comments "
                   "(`{gh_cmd} read '{\"endpoint\": \"issue_comments\", \"number\": <PR>, \"page\": 1}'` and its "
                   "later pages while `next_page` is true) counts only when the owner account or the pull request's "
                   "author wrote it,",
                   "Such a comment counts for the head only when it is newer than the head's arrival on the pull "
                   "request, which is the time of your own push of it or else the earliest of the `started_at` of "
                   "its check runs and the `created_at` of its commit statuses, or when CodeRabbit answered it on "
                   "that head: on a head with the setting, a CodeRabbit run of the head that started after the "
                   "request (a status by its `created_at`); on a head without it no run shows that, since the "
                   "push's own pass starts one too.",
                   "A commit's own date is not its arrival: a head pushed after a request for the head before it "
                   "gets its own request.",
                   # The wait for an answer is bounded: one more request, then the owner decides.
                   "A request that counts for the head but that no CodeRabbit run of the head followed within a "
                   "few minutes went unanswered: ask once more although it counts, and when that request goes "
                   "unanswered too, end `review_status: blocked` with that reason instead of waiting again.",
                   "After a second unanswered request it waits no more: item 5 ends the run blocked."):
        assert phrase in autodev, phrase
    assert "one newer than the head commit" not in autodev


def test_pr_review_autodev_counts_only_a_trusted_accounts_request_for_coderabbit():
    """CodeRabbit on #1030: item 5 counted any earlier `@coderabbitai review` comment by its words and its time, so a
    comment from anyone who can comment on the pull request could use up the head's requests and leave the run
    waiting, or blocked after a second unanswered one."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    autodev = review[review.index("## Autodev mode"):]
    # On to the sentence's end, so a third account added to the two fails the pin.
    assert ("counts only when the owner account or the pull request's author wrote it, matched by its numeric "
            "`user.id` (the owner's is `OWNER_ID` in `src/schedules/gate.py`, the author's the `user.id` that the "
            "`pull` read gives), as item 3 counts a bot's reply only to a comment by the agent or the owner: anyone "
            "who can comment can post the same words, and such a comment would use up the head's requests.") in autodev
    assert "is true) counts for the head only when it is newer than" not in autodev
    # The flow names the constant, so a rename leaves it pointing at nothing.
    from src.schedules import gate
    assert isinstance(gate.OWNER_ID, int) and not isinstance(gate.OWNER_ID, bool)


def test_pr_review_reads_a_coderabbit_run_as_a_check_run_or_a_commit_status():
    """CodeRabbit on #1030: the merge gate, the round rule and autodev items 5 and 9 read only CodeRabbit's check
    run, so a review it reported as a commit status, or one on a platform without check runs, never counted, and
    each of them asked again and spent the allowance on a head that already had its review."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for phrase in (
            # Step 3 defines the run once, and the round rule, the claim and the attempt state read it.
            "CodeRabbit's run of a head is its `CodeRabbit` check run or its newest commit status for that head, one "
            "whose `creator` is CodeRabbit's account: a status in the state `pending` is a run still going, and a "
            "check run concluded `success` or a status in the state `success` is a completed review, read under "
            "[Verify completion evidence](#verify-completion-evidence) like any other, so CodeRabbit's review output "
            "has to cover that head as well.",
            "On a platform that gives CodeRabbit neither a check run nor a commit status, its completed review of "
            "that head stands for a completed run.",
            "(for CodeRabbit its reply to the request or its run of the head as "
            "[step 3](#3-obtain-reviews-for-the-current-head) defines it, for Copilot",
            "For CodeRabbit, read an attempt's state from its own run of the head, its check run or its commit "
            "status ([step 3](#3-obtain-reviews-for-the-current-head)), and from nothing else.",
            "read its check runs and commit statuses, and request one as for any other round when no run of that "
            "head is going or has completed a review. |",
            "Read CodeRabbit's answer from its run of the head, its check run or its commit status as "
            "[step 3](#3-obtain-reviews-for-the-current-head) says, or on a platform that gives it neither from its "
            "reply and its review: a review going or finished, or a quota result."):
        assert phrase in review, phrase
    autodev = review[review.index("## Autodev mode"):]
    # The broker's commit_status read is GitHub's combined status, whose entries name no creator.
    assert ("A CodeRabbit run of a head is its `CodeRabbit` check run "
            "(`{gh_cmd} read '{\"endpoint\": \"check_runs\", \"sha\": \"<sha>\"}'`) or its newest commit status for "
            "that head, the entry of `statuses` in "
            "`{gh_cmd} read '{\"endpoint\": \"commit_status\", \"sha\": \"<sha>\"}'` whose `context` is CodeRabbit's: "
            "a status in the state `pending` is a run in progress and one in the state `success` a run concluded "
            "`success`, which, like a check run concluded `success`, is CodeRabbit's review only as "
            "[Verify completion evidence](#verify-completion-evidence) reads it, with its review output covering "
            "that head.") in autodev
    for gone in ("Read CodeRabbit's answer from its check run on the head",
                 "read an attempt's state from its own check run on the head",
                 "its reply to the request or its check run on the head",
                 "concluded `success` in its check runs",
                 "every run that concluded `success` was a finished review"):
        assert gone not in review, gone


def test_pr_review_looks_up_a_bots_completion_signal_before_deciding_it():
    """Report #963: a round's completion was decided from CodeRabbit's check run before claim_lookup."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    start = review.index("### Verify completion evidence")
    completion = review[start:review.index("### Quota, rate limits and errors", start)]
    for phrase in ("call `claim_lookup` for that bot's completion signal before deciding its completion "
                   "from a check run or a summary",
                   # A claim's key is its subject and statement, so a subject each session words its own way
                   # would scatter the verdicts over claims no lookup finds together.
                   "with `query` set to the subject `<bot login> completion signal` (for CodeRabbit, "
                   "`coderabbitai[bot] completion signal`), and record what you observed with `claim_record` "
                   "afterwards under that same `subject`",
                   "one fixed subject per bot lets one lookup find what every session recorded about that bot",
                   "it never replaces reading the current head's evidence above"):
        assert phrase in completion, phrase


def test_pr_review_says_a_relayed_unit_extends_a_parents_allowance_hold():
    """Report #913: #912 let a relayed unit's window cover the parent, and item 4 still gave 120 seconds."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    start = review.index("**Heartbeat while you hold it.**")
    heartbeat = review[start:review.index("**Publish and release when the round ends.**", start)]
    for phrase in ("A unit you acquire by relay for a child counts as one of your own here",
                   "an allowance you hold keeps excluding other sessions after you stop calling until "
                   "that unit's `checkpoint_due` has passed as well, at most 300 seconds after the relayed "
                   "`acquire`, so up to 180 seconds past the 120 seconds that call alone would give",
                   "also when the child has released the unit or recovered meanwhile"):
        assert phrase in heartbeat, phrase


def test_pr_review_reruns_runnerless_jobs_before_ready():
    """2026-12-16: heads stayed red on macOS jobs no runner picked up. Short anchors name the operations
    (#987: tests that pin whole sentences broke on every rewording)."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    for anchor in ("no runner picked it up", "`gh run rerun <run-id> --failed`", "`run-now --mode resume --pr N`",
                   "`review_status: blocked`", "`next_attempt`", "[gate rule 1](autodev-gate.md#rules)",
                   "re-run a workflow job"):
        assert anchor in review, anchor


def test_pr_review_runs_the_thread_check_command_before_ready_and_both_completions():
    """2026-12-16: pull requests were reported ready, and merged, with threads still open. #987 moved
    the check's conditions into `pr_threads.py --check-complete` and the broker's `check_complete`
    (tests/test_pr_threads.py, tests/test_schedules_broker.py): the flow names the command, its exit
    code and where it runs (step 5, items 3, 8 and 10, the operations table), and this test checks
    those anchors rather than the flow's sentences, which broke on every rewording (#987)."""
    review = " ".join(FlowCatalog().load("pr-review").content.split())
    merge = review[review.index("## 5. Merge when ready"):review.index("## 6. Report the outcome")]
    for anchor in ("`pr_threads.py N --check-complete`", "`--mode autodev`", "exits 0",
                   "`--exempt c<first>@c<newest>`", "on GitLab", "`no-merge`"):
        assert anchor in merge, anchor
    autodev = review[review.index("## Autodev mode"):]
    sources = autodev[autodev.index("3. **Findings come only from trusted sources**"):autodev.index("4. **Your own")]
    assert "item 10" in sources and "`--exempt`" in sources
    limit = autodev[autodev.index("8. **The bot-round limit**"):autodev.index("9. **No waiting")]
    assert "item 10" in limit and "`review_status: complete_with_followups`" in limit
    completion = autodev[autodev.index("10. **Never merge"):autodev.index("**The result**")]
    for anchor in ("`review_status: complete`", "`complete_with_followups`", "`{gh_cmd} check_complete",
                   "`pr_threads.py N --check-complete --mode autodev`", "`for_owner`", "`review_status: blocked`",
                   "[step 4](#4-resolve-findings-and-repeat)"):
        assert anchor in completion, anchor
    table = autodev[:autodev.index("1. **Every push")]  # the operations table
    assert "`{gh_cmd} check_complete" in table and "`findings`" in table and "`next_page`" in table
    # The conditions live in the code now, not in sentences of the flow.
    for condition in ("lists no unresolved thread and no resolved thread whose last comment is not yours",
                      "a thread's last comment is not the check", "newer than the round's answer"):
        assert condition not in review, condition


def test_pr_queue_pins_the_steps_a_single_review_cannot_know():
    """#510: a queue was improvised once per item. Each step below had to be rediscovered."""
    catalog = FlowCatalog()
    queue = " ".join(catalog.load("pr-queue").content.split())
    for phrase in (
            # A stored rerere resolution hid a conflict in a local chain simulation.
            "git -c rerere.enabled=false merge --no-ff",
            "a stored resolution from an earlier attempt hides a conflict",
            # Two merge bases: ort resolved the item while GitHub reported a conflict.
            "git merge-base --all",
            "Plan a merge of the target into that item right after its predecessor lands",
            # Every merge invalidates the simulation the queue was planned on.
            "Repeat the simulation after every merge",
            "Re-simulate the remaining items on a fresh throwaway branch",
            # A check red on every item because of the target's own state.
            "workflow_dispatch",
            # The approval requirement and who may bypass it, read rather than assumed.
            "an account cannot approve its own request",
            # pr-review's own rules are not relaxed by the queue.
            "merge no other item's branch into it",
            "a queue run carries `no-merge` into every item it\nstarts",
            "Carrying `no-merge` takes none of those conditions away.",
            # A named missing review is a blocker, never a second way to count as ready, so the whole
            # sentence is pinned past its last word.
            "An item counts as ready only with both reviews; otherwise it is not ready, and the report names "
            "the missing review as its remaining blocker.",
            "Being next in a queue is not consent to merge an item,",
            "the merges are the owner's to make",
            # Corrections from the first review round of this flow, each of which a
            # reader would otherwise have to rediscover the way the queue did.
            "Do not\nstop at the first conflict",
            "git refuses to delete the branch that is checked\nout",
            "An item opened from a fork has its\nhead in that fork",
            "declares the `workflow_dispatch` trigger on\n   that repository's default branch",
            "re-simulate and run it again\nwhen a head changes",
            "GitHub's default `pull_request` checkout is the merge of the head into the\nbase",
            # Second review round of this flow.
            "Do not push the simulation to the target repository.",
            "the surface is the whole execution graph and not\n   the YAML",
            "a private target never goes to a public\n   repository",
            "gh workflow run vulnerability-scan.yml --repo <simulation repository>",
            "Resolve every item to its exact current head SHA",
            "Run step 3's checks again on that new simulation",
            "Fetch the target branch from the remote that step 1 verified holds it",
            # Third review round of this flow.
            "the no-push\nrule covers the simulation rather than the flow",
            "The one push this flow does make is the\ntarget merge into an item's own branch",
            "Read `FETCH_HEAD`\nimmediately after the target fetch",
            "each with\nthe same `-c rerere.enabled=false`",
            "a contributor\n   with a branch in the target can add any of that just as a fork can",
            "a head in a fork belongs\n   to its owner",
            "gh api --paginate repos/<owner>/<repo>/rulesets",
            "**This flow does not merge, and it never widens authorization.**",
            "That is one fetch per item: two items on the same remote are two refs",
            "Fetch every remaining item's head from the remote that holds it and re-resolve",
            "Read it from the remote's URL (`git remote -v`),\nnot from its name",
            "A predecessor that lives only in a fork cannot be a base",
            "compare that\ncount with the required one",
            "That is a consequence of the deletion, not of the\nmerge",
            "count the eligible approvers",
            # Running this flow on its own queue: a shortened head SHA made every
            # item report what reads like a conflict and is none.
            "A SHA named in a fetch is the whole forty characters.",
            "git rev-parse --verify <item head>^{commit}",
            # A branch dispatch is not a fork trigger, so the run receives every
            # secret the destination reaches, inherited organization ones included.
            "A `workflow_dispatch` run on a branch is not a fork trigger",
            "inherits an organization\n   secret set to all repositories without anyone",
            "an unread list is not\n   an empty one",
            # Copilot, on that same paragraph: the lists are paginated, the
            # environments were missing, and an ephemeral runner is not the property.
            "gh api --paginate repos/<owner>/<repo>/environments/<name>/secrets",
            "an ephemeral runner is not the property that would",
            "dispatch is the exception rather than the second of two equal options",
            # Second Copilot and CodeRabbit round on that paragraph: the gate sat
            # after the push, the organization list does not exist for a user-owned
            # repository, and two of the requirements were not enforceable at all.
            "Establish it before the push and not before the dispatch",
            "a user-owned repository has no\n   organization list",
            "a rule that counted it as a reachable\n   credential would refuse every dispatch ever",
            "that file comes from the simulation and an item\n   can rewrite it",
            "no\n   identity federation that accepts that repository",
            # Third round on that paragraph: a repository runner list hides an
            # organization runner shared through a group, and the token leaves marks
            # in the owner that no branch deletion takes back.
            "orgs/<owner>/actions/runner-groups",
            "repository's runner list does not show an organization runner shared",
            "a package published with the token lives in the owner's namespace",
            "one of the two events GitHub does not suppress when the token creates them",
            "read the destination's owner as the blast radius",
            "stop extending this list",
            "the run left no package in the owner's namespace",
            # The gate asked for empty lists, and every organization has a default
            # runner group, so that would have refused every organization.
            "Readable rather than empty, because an entry is not the same as a reach",
            "a group with no runner in it puts no runner within reach",
            # A visibility of `selected` names a list; it does not say who is on it.
            "orgs/<owner>/actions/secrets/<name>/repositories",
            "A `visibility` of `selected` means\n   a list decides",
            "`private` covers only the private ones, so a public destination sits",
            "its\n   own `allows_public_repositories` says it may",
            "an empty list under `all` is no absence of reach",
            # A group list says which groups exist, not which runners are in them.
            "orgs/<owner>/actions/runner-groups/<id>/runners",
            "a self-hosted runner is in reach exactly when it\n   sits in a group that covers the destination"):
        assert " ".join(phrase.split()) in queue, phrase
    for gone in ("or the report names the missing review as that item's remaining blocker",
                 "as ready with neither"):
        assert gone not in queue, gone
    review = " ".join(catalog.load("pr-review").content.split())
    assert "run [pr-queue](pr-queue.md) instead" in review


# The autodev flows (#346): the dispatcher and the gate's rules have no persona; each stage
# and delegated step declares its agent with exact skills and implants (design 8.5, 9.1).
AUTODEV_PERSONAS = {
    "autodev": None,
    "autodev-gate": None,
    "autodev-select": {
        "agent": "product_manager",
        "skills": ["skill-product-frameworks", "skill-decision-frameworks", "skill-analysis-critical",
                   "skill-structured-output"],
        "implants": ["implant-verify-assumptions", "implant-second-order-thinking"]},
    "autodev-implement": {
        "agent": "software_engineer",
        "skills": ["skill-dev-clean-code", "skill-dev-testing", "skill-dev-debugging", "skill-dev-security",
                   "skill-git-conventions", "skill-structured-output"],
        "implants": ["implant-regression-first", "implant-iteration-budget"]},
    "code-review-pass": {
        "agent": "code_reviewer",
        "skills": ["skill-dev-clean-code", "skill-dev-testing", "skill-dev-security", "skill-dev-debugging"],
        "implants": ["implant-chain-of-verification", "implant-regression-first"]},
    "change-premortem": {
        "agent": "sysadmin",
        "skills": ["skill-dev-security", "skill-dev-testing", "skill-error-recovery", "skill-system-design"],
        "implants": ["implant-premortem", "implant-second-order-thinking"]},
}


@pytest.mark.asyncio
async def test_builtin_flow_personas_build_complete_bundles(monkeypatch):
    """A declared persona must activate: unknown or invalid components would fail every run.

    Builds real source components at a fixed tier without initializing a vector
    index or model. Declared selections do not require semantic retrieval.
    """
    from src import flow_persona
    from types import SimpleNamespace
    from src.engine import embedder, enrichment
    from src.engine.skills import SkillRetriever
    from src.engine.implants import ImplantRetriever
    from src.engine.persona_bundle import build_persona_bundle

    monkeypatch.setattr(enrichment, "resolve_profile", lambda query: None)
    monkeypatch.setattr(embedder, "_get_model", lambda: pytest.fail("Flow bundle validation must not load an embedding model"))
    # Exact component selections still use the real formatters, but do not need
    # retriever construction, indexes or an embedding model on a clean runner.
    monkeypatch.setattr(enrichment, "_skill_retriever", SimpleNamespace(
        format_skills_for_prompt=lambda items, **kwargs:
            SkillRetriever.format_skills_for_prompt(None, items, **kwargs),
    ))
    monkeypatch.setattr(enrichment, "_implant_retriever", SimpleNamespace(
        format_implants_for_prompt=lambda items:
            ImplantRetriever.format_implants_for_prompt(None, items),
    ))
    catalog = FlowCatalog()
    declared = {flow_id: flow_persona.declared(catalog.load(flow_id).content)
                for flow_id in catalog.ids()}
    for flow_id, spec in declared.items():
        if spec is None:
            continue
        flow_persona.check_known(spec)
        if not {"skills", "implants"} <= set(spec):
            continue  # Omitted lists retrieve by relevance, which needs the index.
        bundle = await build_persona_bundle(spec["agent"], flow_id, tier="standard",
                                            selection=flow_persona.selection(spec))
        assert bundle.skills_loaded == spec["skills"]
        assert len(bundle.implants_loaded) == len(spec["implants"])
    assert declared["documentation-refresh"]["agent"] == "tech_writer"
    assert declared["thread-close"]["agent"] == "investigative_analyst"
    assert declared["issue-plan"]["agent"] == "system_architect"
    assert declared["issue-implementation"]["agent"] == "software_engineer"
    assert declared["pr-review"]["agent"] == "code_reviewer"
    assert declared["ab-eval"]["agent"] == "ai_senior_engineer"
    assert declared["issue-agent"] is None
    for flow_id, spec in AUTODEV_PERSONAS.items():
        assert declared[flow_id] == spec


def test_list_flows_shows_the_autodev_flows_with_their_personas(tmp_path):
    from src.user_flows import FlowLibrary

    listed = {flow["id"]: flow for flow in
              FlowLibrary(FlowCatalog(), user_dir=tmp_path / "library").list("builtin")["flows"]}
    for flow_id, spec in AUTODEV_PERSONAS.items():
        assert "persona_error" not in listed[flow_id]
        assert listed[flow_id]["persona"] == spec
        assert listed[flow_id]["persona_source"] == ("frontmatter" if spec else None)


def test_autodev_implement_tests_a_relaxed_check_against_its_property():
    """Report #860: a fix skipped a mode check for every non-regular file and reopened what it refused."""
    implement = " ".join(FlowCatalog().load("autodev-implement").content.split())
    start = implement.index("**Not clean:**")
    not_clean = implement[start:implement.index("**The limit**", start)]
    for phrase in ("A fix that skips, narrows or relaxes a check names, in its commit message, the property "
                   "the check protects",
                   "the same commit adds a test of the newly accepted case against that property, "
                   "not only against the finding that asked for the change, so the checks before the commit "
                   "run it and the reviewed head holds it"):
        assert phrase in not_clean, phrase
    # A test added after the commit would miss the head handed over for review.
    assert "before the next review adds a test" not in not_clean
    # A clean round defers low and info fixes past the pre-mortem; a relaxed check among them keeps the rule.
    deferred = implement[implement.index("edit after the pre-mortem"):implement.index("**Clean**")]
    assert ("An edit among them that skips, narrows or relaxes a check follows the rule of step 6: its commit "
            "names the property the check protects and adds the test of the newly accepted case against it."
            in deferred)


def test_autodev_interactive_push_accepts_the_github_address_without_dot_git():
    """Report #913: a cloud checkout's origin had no `.git`, so a run pushed to a URL the rule never named."""
    autodev = " ".join(FlowCatalog().load("autodev").content.split())
    assert ("are `https://github.com/<repository>.git`, `https://github.com/<repository>` (a clone of the "
            "address without `.git`) or `git@github.com:<repository>.git` for the run's repository") in autodev
    assert "with git's certificate and host-key checks left on" in autodev


def test_autodev_push_check_reads_the_head_from_the_branch():
    """Report #932: the broker's change check ran first on a typed head id that named no commit."""
    autodev = FlowCatalog().load("autodev").content
    assert ('head=$(git -C <checkout> rev-parse --verify refs/heads/<branch>) &&\n'
            '   echo "checked head: $head" &&\n'
            '   .venv/bin/python - <checkout> <pinned> "$head" <label>...') in autodev
    assert "rev-parse <branch>" not in autodev
    assert ("It names the branch as `refs/heads/<branch>`, so a tag or another ref with the same short name "
            "cannot stand in for it") in " ".join(autodev.split())
    assert "<checkout> <pinned> <head> <label>..." not in autodev
    assert ("the snippet reads `<head>` from the run's branch with `git rev-parse` instead of taking an id "
            "typed by hand") in " ".join(autodev.split())
    # The push sends the SHA the check printed: a commit made after the check stays unpushed.
    assert ("The push then names that printed SHA as `<head>` and never resolves the branch again, so a commit "
            "made after the check cannot reach the repository unchecked") in " ".join(autodev.split())
    assert ("`<head>` being the full SHA the checks below printed as `checked head`") in autodev


def test_delegated_step_flows_defer_to_the_prepared_package():
    """Design 8.5: a prepared worker follows its package, not the flow's persona and activation."""
    catalog = FlowCatalog()
    for flow_id in ("code-review-pass", "change-premortem"):
        text = catalog.load(flow_id).content
        assert "## As a delegated worker" in text
        assert "the package and its worker rules govern" in text
        assert "ReviewPayload" in text
    readme = (catalog.directory / "README.md").read_text(encoding="utf-8")
    delegated = readme.split("## Delegated workers", 1)[1].split("\n## ", 1)[0]
    assert "task material for a prepared worker" in delegated
    assert "role activation do not apply" in delegated


def test_readme_catalog_lists_every_builtin_flow():
    catalog = FlowCatalog()
    readme = (catalog.directory / "README.md").read_text(encoding="utf-8")
    table = readme.split("## Available flows", 1)[1].split("\n## ", 1)[0]
    assert [flow_id for flow_id in catalog.ids() if f"]({flow_id}.md)" not in table] == []


@pytest.mark.asyncio
async def test_event_storming_runs_on_existing_tools_agents_and_pin_limit():
    """Issue #1004: the storm uses only today's tools and agents, and its caps follow the pin limit."""
    import re

    import src.server as server
    from src import flow_persona
    from typing import get_args

    from src.schemas.subagent import Check, PreparationRequest
    from src.workmap import store

    catalog = FlowCatalog()
    text = catalog.load("event-storming").content
    flat = " ".join(text.split())
    assert flow_persona.declared(text)["agent"] == "system_architect"
    agents = catalog.directory.parent / "agents"

    # Every agent the flow names runs a worker, and get_subagent_context reads both its system prompt
    # and its compact profile (read_agent, then read_profile), so a worker agent needs both files.
    workers = {path.name for path in agents.iterdir()
               if (path / "system_prompt.mdc").is_file() and (path / "subagent.mdc").is_file()}

    # Every backticked snake_case name is a registered tool, one of its parameters, a worker agent, a
    # worker check status, or a work-map operation, edge type, risk or status: nothing is invented.
    # One-word names are checked where the flow calls them an edge.
    tools = await server.mcp.list_tools()
    registered = {tool.name for tool in tools}
    parameters = {name for tool in tools for name in tool.inputSchema.get("properties", {})}
    known = (registered | parameters | set(store.OPERATIONS) | set(store.EDGE_TYPES) | set(store.RISKS)
             | set(store.PARENT_STATUSES) | set(store.SERVER_STATUSES)
             | set(get_args(Check.model_fields["status"].annotation)) | workers)
    named = set(re.findall(r"`([a-z][a-z0-9]*_[a-z0-9_]+)", text))
    assert {"workmap_update", "workmap_view", "get_subagent_context"} <= named & registered
    assert sorted(named - known) == []
    edges = set(re.findall(r"`([a-z_]+)` edges?\b", text))
    assert {"depends_on", "supersedes", "verifies"} <= edges <= set(store.EDGE_TYPES), edges

    # Every worker's agent exists and its result type is one the exchange accepts; a verifier is a review.
    table = text.split("## The map", 1)[1].split("\n**", 1)[0]
    rows = [[cell.strip() for cell in line.split("|")[1:-1]] for line in table.splitlines()
            if line.startswith("| ") and not line.startswith("| Stage") and "---" not in line]
    assert len(rows) == 13, [row[1] for row in rows]

    def max_items(schema):
        """The pin limit wherever the schema of the optional list places it."""
        values = schema.values() if isinstance(schema, dict) else schema if isinstance(schema, list) else ()
        if isinstance(schema, dict) and "maxItems" in schema:
            return schema["maxItems"]
        return next((found for value in values if (found := max_items(value)) is not None), None)

    limit = max_items(PreparationRequest.model_json_schema()["properties"]["workmap_inputs"])
    assert isinstance(limit, int), limit
    numbers = {word: n for n, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen twenty".split(), 1)}

    def cap(pattern):
        """The number a sentence of the flow names, written as a word."""
        found = re.search(pattern, flat)
        assert found, pattern
        return numbers[found.group(1)]

    # Every row's pins fit the limit: a pins cell names nodes only in backticks, each a node the map
    # defines or a group at its cap, or through the one phrase below; any other word fails the test.
    roles = cap(r"A storm has at most (\w+) roles")
    caps = {"chaos-*": roles, "story-*": roles, "vote-*": roles}
    for nodes in (row[1] for row in rows):
        group = re.match(r"`(actors|report)-", nodes)
        if group:
            caps[f"{group.group(1)}-*"] = numbers[re.search(r"at most (\w+)", nodes).group(1)]
    assert set(caps) == {"actors-*", "report-*", "chaos-*", "story-*", "vote-*"}, caps
    singles = {name for name in (re.match(r"`([^`]+)`", row[1]).group(1) for row in rows)
               if "<" not in name}

    def pin_count(pins):
        """The most nodes a pins cell can name: one per name, a group's cap per group."""
        names = re.findall(r"`([^`]+)`", pins)
        assert all(name in caps or name in singles for name in names), (pins, singles)
        serving = caps["report-*"] if "the reports that serve the role" in pins else 0
        rest = re.sub(r"`[^`]+`|the reports that serve the role|\b(?:none|every|and)\b|,", "", pins)
        assert not rest.strip(), (pins, rest)
        return sum(caps.get(name, 1) for name in names) + serving

    for stage, nodes, worker, depends_on, pins in rows:
        assert pin_count(pins) <= limit, (nodes, pins, pin_count(pins))
        names = re.findall(r"`([a-z_]+)`", worker)
        if names:
            agent, result_type = names if len(names) == 2 else (None, names[0])
            assert agent is None or agent in workers, (stage, agent)
            assert result_type in {"generic", "review", "implementation", "research"}, (stage, result_type)
        if "`verifies`" in nodes:
            assert worker.endswith("`review`"), nodes
        # A decision never settles without a worker result: nothing depends on one or pins one.
        assert not re.search(r"`(?:roles|role-[^`]*|mark-[^`]*)`", depends_on + pins), (nodes, pins)
        # The brief pins every actors node, and a role package pins the brief and its reports.
        for every, extra in (("chaos-*", "brief"), ("story-*", "brief"), ("vote-*", "timeline")):
            if f"every `{every}`" in pins:
                assert set(re.findall(r"`([^`]+)`", pins)) == {every, extra}, (nodes, pins)
        if nodes.startswith("`actors-"):
            assert numbers[re.search(r"at most (\w+)", nodes).group(1)] <= limit, nodes
        if nodes.startswith("`report-"):
            assert numbers[re.search(r"at most (\w+)", nodes).group(1)] <= limit - 1, nodes
    examples = flat.split("**The closest canonical agent per role,**", 1)[1].split("with the role's brief", 1)[0]
    for agent in re.findall(r"`([a-z_]+)`", examples):
        assert agent in workers, agent

    # The tally pins the timeline and one ballot per role, so the role cap is one below the pin limit.
    assert roles <= limit - 1 and cap(r"Propose at most (\w+) roles") == roles
    assert cap(r"pins at most (\w+) work-map nodes \(`workmap_inputs`\)") <= limit
    assert "Never draw a `depends_on` edge onto one" in flat
    # A role brief becomes a worker's task, so it comes from the parent's own record, never from a
    # result drawn from the sources; a merge checks each role's stickies arrive unchanged; and a rule
    # a role cannot meet goes to the user after the second failed attempt instead of looping.
    assert "copied from its `role-<slug>` node, which only the parent writes" in flat
    assert "appears exactly once with its text, mark, reference and flag unchanged" in flat
    assert "After the second failed attempt of the same role on the same rule" in flat
    assert "stop retrying and ask the user whether to waive that rule for that role" in flat
    assert "both report a waived check as `not_run`, citing the mark, instead of failing it" in flat
    # A lost sticky is the merge worker's fault: the merge is retried with the role results kept,
    # its preservation check is never waived, and a check left unrun without a mark is no waiver.
    assert "keep them all and prepare `merge-chaos` again with a new `attempt_id`" in flat
    assert "`preserved` is never waived" in flat
    assert "A check left unrun is not a waiver." in flat
    # Staleness reaches only a replaced node's direct dependants, so a redo launches nothing behind one,
    # and a ballot the user leaves out is set aside so that the tally can still run.
    assert "Launch nothing that depends on a stale node, directly or through others" in flat
    assert ("set that `vote-<role>` `blocked` with the mark as its reason whatever its result, "
            "remove the tally's `depends_on` edge") in flat
    assert "No later stage uses a blocked ballot, so its own checks need no mark" in flat
    assert "After the second attempt that leaves a check unrun without its mark, stop" in flat
    # Round 2 of #1037: each unrun check needs its own mark, never one shared with another check
    # or with `preserved`; replacement verifiers are bounded; a role change and the brief's
    # replacement land in one revision; and the report counts launches from a log, not packages.
    assert "match each `not_run` check to its own mark" in flat
    assert "A mark covers one check of a node, and no mark covers `preserved`." in flat
    assert "The second verifier of the same timeline result that does not cover it ends the retries" in flat
    assert ("keep stage 8 unstarted and the report unwritten, and report the timeline's verification to the "
            "user as a blocker") in flat
    assert ("Write the changed `role-*` nodes and the brief's replacement in one `workmap_update` call, "
            "which applies its operations together or not at all") in flat
    assert "That log, and for an unlogged attempt a result on its node, give the workers that ran" in flat
    assert "from the launch log, as orchestrate asks" in flat
    # The review of that commit: the verifier bound counts by the timeline's current result and
    # yields to the user's acceptance, a dropped role's nodes are set aside, a logged-less attempt
    # that holds a result still ran, and the catalog names the launch log.
    assert ("Once the user accepted the timeline at V4, as orchestrate's step 6 allows, stage 8 and the report "
            "use it without reading a verifier's result, and no verifier is added for it") in flat
    assert "count the superseded verifier nodes whose record pins the timeline's current result" in flat
    assert ("A dropped role's `chaos-`, `story-` and `vote-` nodes are set `superseded` with the reason, "
            "never replaced") in flat
    assert ("An attempt with no launch line ran if a shortfall line names it or its node record holds a result "
            "for that attempt: count it.") in flat
    assert "for the tally's check of that role's ballot, leaves that role out of the vote" in flat
    assert ("the replacement merges and tally depend on only the nodes of the roles that remain and, "
            "beside the brief or the timeline, pin only those, so no `depends_on` edge reaches") in flat
    assert "or a `not run` check, to match each to its mark" in flat
    assert "marks the reports stale in the same call" in flat
    # An independent review of 3c41f96: no depends_on edge marks a verifier stale, so a redo sets the
    # replaced timeline's open verifiers aside, at once and after a context loss; a kept chaos node
    # waits for the replacement report's roles; the vote count takes the hot spots from the
    # timeline's summary and a timeline without one skips the vote; no worker searches the web; and
    # a verifier is rated standard, since one rated high would need V3 itself.
    assert ("each verifier of the old timeline that is not settled or set aside is set `superseded` "
            "with the reason") in flat
    assert ("A verifier has no `after` list: one that verifies a node set aside, and is neither settled "
            "nor set aside itself, was left behind by a replaced timeline") in flat
    assert ("only once the replacement report has settled and its `roles:` line still leaves the role "
            "out") in flat
    assert "The result's summary starts with `hot spots: <n>`" in flat
    assert "or the number of hot spots in the timeline's summary times that maximum" in flat
    assert ("A timeline with no hot spots leaves nothing to vote on: set every `vote-<role>` and the "
            "`tally` `blocked` with that reason") in flat
    assert "which also forbid web search and any other request to the internet" in flat
    assert "`standard` for the research, role, merge, timeline and verifier nodes" in flat
    # The second review of 7468527: `blocked` marks no dependant stale, so a vote or tally blocked
    # only because an earlier timeline had no hot spots is replaced once a replacement timeline has
    # some, in stage 8, at once (Redo item 2) and after a context loss (Redo item 5), where only a
    # block whose reason still holds is skipped.
    stage8 = flat.split("### 8. Hot spot vote", 1)[1].split("## Redo", 1)[0]
    redo = flat.split("## Redo", 1)[1].split("## Rules", 1)[0]
    item2 = redo.split("2. Replace each stale node", 1)[1].split("3. A stale node that did not pin", 1)[0]
    item5 = redo.split("5. Launch nothing that depends on a stale node", 1)[1].split("The fix of a failed", 1)[0]
    for name, part in (("stage 8", stage8), ("redo item 2", item2), ("redo item 5", item5)):
        assert "blocked only because an earlier timeline had no hot spots" in part, name
    assert "is set `superseded` with the reason and replaced, as [Redo](#redo) says" in stage8
    assert "A stale node `blocked` for a reason that still holds" in item2
    assert "set it `superseded` with the reason and replace it too, the ballots before the tally" in item2
    assert ("That tally shows no stale mark until its ballots are set `superseded`, since `blocked` marks no "
            "dependant stale") in item2
    assert "not itself `superseded` or `refuted`, nor `blocked` for a reason that still holds" in item5
    assert "has lost it once the current timeline has hot spots, counted as stage 8 says, so replace it" in item5
    # The same review: the verifier's third check also covers the hot spot count that stage 8 reads
    # from the timeline's summary, so the checks stay three, and a count the summary does not give is
    # read from the timeline's result, never taken as zero.
    verify = flat.split("- **Verify:** `verify-timeline`", 1)[1].split("- **Redo:**", 1)[0]
    assert ("and that the hot spots are sound: each names existing stickies, and the result's summary "
            "starts with `hot spots: <n>` giving their number") in verify
    assert "its package names the three checks in `acceptance_criteria`" in verify
    assert ("When the summary does not start with `hot spots: <n>`, or its `<n>` is not a number, read the "
            "timeline's result") in stage8
    assert "count its hot spots before you launch or block a ballot: a missing count is never zero" in stage8
    assert "the timeline also for its hot spot count when its summary does not give one" in flat
    # CodeRabbit's review of 2523804: a node's record counts checks and never names them, so the parent
    # matches the verifier's checks to its three criteria by ID and a merge's or the tally's to the set
    # it owes, a check missing or repeated counting as one left unrun.
    stage4 = flat.split("### 4. Chaos round", 1)[1].split("### 5. Story mining", 1)[0]
    rules = flat.split("## Rules", 1)[1].split("## Report", 1)[0]
    assert "named `<slug>: <rule>` for each rule its package lists in `acceptance_criteria`" in stage4
    assert "One of them per role, on the rule `preserved`, checks that every sticky" in stage4
    assert "A check left out is no pass either." in stage4
    assert ("The map counts a result's checks by status and never compares them with the checks the result "
            "owes") in stage4
    assert "read its result as well, the reason being to match its checks to the set it owes" in stage4
    assert ("for the tally, exactly one for each ballot it pins and one `not_run` citing its mark for each "
            "role a mark leaves out of the vote") in stage4
    assert "A check missing or repeated counts as an unrun check without its mark" in stage4
    assert "A `not_run` check of the set is matched to its mark as above." in stage4
    assert "it reports each as one check of its result, named by that criterion's ID" in verify
    assert "read the result of the verifier that pins the timeline's current result and is not set aside" in verify
    assert "a record counts checks and never names them" in verify
    assert "Unless each of the three criteria has exactly one check named by its ID, and that check passed" in verify
    assert "and use the timeline once a verifier's checks match its three criteria" in verify
    assert "fewer than three passed checks" not in flat
    assert "checks each ballot in one check named by its role" in stage8
    assert ("the timeline's verifier, each merge and the tally before their use, to match their checks to the "
            "checks they owe") in rules
    # The same review: a new attempt clears the last one's checks, so each shortfall goes into the launch
    # log before the next package, and after a context loss the bounds count from those lines.
    packages = flat.split("**Every package**", 1)[1].split("## Stages", 1)[0]
    assert "A new attempt clears the last one's checks from the node's record" in packages
    assert ("So when a result holds a check that failed, was left unrun without its mark, or is missing or "
            "repeated, append one more line to that log before you prepare any node again") in packages
    assert "That line records no launch, though the attempt it names ran." in packages
    assert ("After a context loss, take each bound's count from these shortfall lines, and from a node's own "
            "result while no shortfall line names its current attempt.") in packages
    # The same review: a ballot the user leaves out is set aside in one call, and stays aside through a
    # timeline without hot spots, both when the ballots are blocked and when they are replaced.
    assert ("A ballot that a `mark-<n>` already set aside is not blocked again: it keeps the mark as its "
            "reason") in stage8
    assert ("read the `mark-*` nodes: a role that a mark leaves out of the vote gets no new ballot, whatever "
            "its ballot's reason says") in stage8
    assert "a ballot whose mark a later reason replaced is set `blocked` with the mark as its reason again" in stage8
    assert "except the ballot of a role that a `mark-<n>` leaves out of the vote, as stage 8 says" in item2
    assert ("Write the mark, the block and the edge's removal in one `workmap_update` call, which applies them "
            "together or not at all") in stage8
    assert "the tally's next package pins the timeline and only the ballots its `after` list names" in stage8
    # The fourth independent review of cdc040a: a summary saying "hot spots: 0" skipped the match of the
    # verifier's checks, which now comes before stage 8 or the report uses the timeline at all.
    assert "before stage 8 or the report uses the timeline at all, its hot spot count included" in verify
    assert "before launching a ballot" not in flat
    # The same review: a record names no failed check, so the parent reads a result whose summary does not
    # name its failed check, the tally names a rejected ballot's rule, and each shortfall is logged once, for
    # the node whose own result fell short, and counted only for the live nodes of its own stage.
    assert ("a role, merge or tally result whose record shows a `failed` check its summary does not name, to "
            "name it in the log and the next package") in rules
    assert "Its summary names each rejected ballot as `<slug>: <rule>`, shortest first" in stage8
    assert "or by its role alone for a tally check left unrun, missing or repeated" in packages
    assert ("Write one line per node and attempt, for the node whose own result fell short: when a merge or the "
            "tally fails a role's check, the line names the merge or the tally, not the role.") in packages
    assert ("Count only the lines and result of the node at hand and, for a role, of its stage's merge or tally, "
            "none of them set aside: a superseded node or one of another stage keeps its own count.") in packages
    assert ("A role's count also takes each failed check of that merge or tally on one of the role's rules, "
            "`preserved` aside; every other check of a merge or the tally counts for that node alone.") in packages
    assert "the missing or repeated checks in `context`" in stage4
    # The same review: Redo items 2 and 5 revive a ballot by the hot spot count stage 8 takes, which falls
    # back on the timeline's result; and, for CodeRabbit, no sentence anywhere says that a blocked ballot or
    # tally is never replaced, which would contradict stage 8 and both items.
    assert "loses its reason once the replacement timeline has hot spots, counted as stage 8 says" in item2
    assert "summary shows hot spots" not in flat
    for sentence in re.split(r"(?<=\.)\s+", flat):
        lower = sentence.lower()
        if "blocked" in lower and re.search(r"\b(?:vote|ballot|tally)", lower):
            assert not re.search(r"\b(?:never|not) (?:be )?(?:replaced|revived)\b", lower), sentence
    # The fifth review of ab9623b: the map writes `verify-timeline` with the rest and a replaced timeline gets
    # its verifier at once, so the call that accepts a timeline at V4, which takes no verdict, sets each open
    # verifier of it aside, in stage 7 and in Redo item 2 alike, and Done waits for none of them.
    assert ("An accepted timeline takes no verdict, so in the `workmap_update` call that accepts it, set "
            "`superseded` with the reason each verifier of it that is not settled or set aside") in verify
    assert "such as the `verify-timeline` written with the map; [Done](#done) then waits for none of them." in verify
    assert "so is each such verifier of the replacement once the user accepts it at V4, as stage 7 says" in item2
    # CodeRabbit's review of df9f25e: a partial, failed or input_required review gives no verdict, so the
    # timeline kept an earlier verifier's V3 while three matching checks let stage 8 start; the timeline is
    # now used only after a completed review with no critical or high finding, and an incomplete one counts
    # under the verifier bound as a review that did not cover it.
    assert ("and use the timeline once a verifier's checks match its three criteria in a completed result that "
            "holds no `critical` or `high` finding") in verify
    assert ("A partial, failed or input_required result does not cover it either, whatever its checks: it gives "
            "no verdict, so the timeline keeps any verdict an earlier verifier gave it") in verify
    # The same review: once every ballot is left out, the tally keeps no edge to the timeline it pins, so a
    # replaced timeline marks it stale nowhere, and the report checks the tally's pin of the timeline in use.
    assert ("The tally pins the timeline but has no `depends_on` edge to it, so once every ballot is left out, "
            "the view never marks the tally stale when the timeline is replaced") in stage8
    assert ("before the report uses the tally, check that its record pins the current result of the timeline in "
            "use (its `inputs` name that timeline and the start of that result's `result_sha256`), and replace a "
            "tally that pins another as [Redo](#redo) says") in stage8
    readme = (catalog.directory / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if "](event-storming.md)" in line)
    assert ("a Markdown report (the timeline, the voted hot spots, the parent's marks and the workers that "
            "ran) beside the log of the workers launched") in row, row


def test_protocol_runs_a_named_flow_before_improvising():
    """A flow the user asked for by name was improvised; the protocol now names that trigger."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for name in ("scripts/templates/routing-protocol-core.md", "CLAUDE.md"):
        flat = " ".join((root / name).read_text(encoding="utf-8").split())
        section = flat.split("## Run a named flow", 1)[1].split(" ## ", 1)[0]
        for phrase in ("call `list_flows` and then `run_flow` for the matching flow before taking any of its steps",
                       '"флоу"', '"по флоу X"', "apply a returned `persona_activation` as a `switch`",
                       "Do not improvise a procedure that an installed flow covers."):
            assert phrase in section, (name, phrase)
    import src.server as server
    instructions = " ".join(server.mcp.instructions.split())
    for phrase in ("When the user names a flow, workflow or ritual, or asks for work by one, in any language",
                   "call list_flows and then run_flow for a matching flow before taking its steps.",
                   "If no flow matches, say so and continue without one.",
                   "Do not improvise a procedure an installed flow covers."):
        assert phrase in instructions, phrase


def test_protocol_switches_back_to_the_previous_persona_after_a_flow():
    """#456: the answers after a flow ran under its persona; every surface that states the flow
    rule now names the role to return to. The review of the fix added that the rule decides over
    keep, which descriptor the switch passes, and what a null previous_persona means; the #778
    review, that it applies only after a flow whose persona_activation the caller applied."""
    from pathlib import Path

    import src.server as server
    from src.engine import protocol_text
    root = Path(__file__).resolve().parents[1]
    rule = ("Once a flow whose `persona_activation` you applied is done, assess the next request that does "
            "not continue it against the last "
            "`previous_persona` that `run_flow` returned, never keep the flow's persona: switch back to that "
            "role with `get_agent_context` (the flow's descriptor as `current_persona`) when it fits, else "
            "call `route_and_load`.")
    for name in ("scripts/templates/routing-protocol-core.md", "CLAUDE.md"):
        flat = " ".join((root / name).read_text(encoding="utf-8").split())
        assert rule in flat.split("## Run a named flow", 1)[1].split(" ## ", 1)[0], name
    for name, text in (("server instructions", server.mcp.instructions),
                       ("server pointer", protocol_text.server_pointer())):
        assert rule.replace("`", "") in " ".join(text.split()), name


@pytest.mark.asyncio
async def test_thread_close_audits_every_installed_tool_and_catalogues_every_server_tool():
    """Static tool names stay complete alongside the runtime proxy family."""
    import re

    import src.server as server

    text = FlowCatalog().load("thread-close").content
    audit = " ".join(text.split("## 4. Audit tool usage", 1)[1].split("\n## ", 1)[0].split())
    for phrase in ("Installed tools are everything the client exposed to the thread",
                   "A tool that no instruction names is `no-rule`",
                   "a `missed` finding is `?`, and a `?` never becomes a memory lesson",
                   "Write one patch for each `missed`, `misused` and `uncatalogued` finding",
                   "**Managed blocks.**", "**One list, one yes.**"):
        assert phrase in audit, phrase
    table = text.split("**Catalogue.**", 1)[1].split("\n## ", 1)[0]
    rows = {line.split("|")[1].strip(" `"): line.split("|")[2]
            for line in table.splitlines() if line.startswith("| `")}
    assert "`<alias>__<tool>`" in rows.pop("mcp-proxy")
    proxy_read = rows.pop('proxy-read')
    assert set(re.findall(r"`([^`]+)`", proxy_read)) == {'code_execute_readonly', 'get_status', 'get_stats', 'get_data_range', 'get_today_stats', 'code_search', 'get_settings'}
    proxy_state = rows.pop('proxy-state')
    assert set(re.findall(r"`([^`]+)`", proxy_state)) == {'skip_break', 'pause_timer', 'start_break', 'resume_timer', 'code_execute'}
    cells = rows.values()
    catalogued = {re.sub(r"\(.*", "", name) for cell in cells for name in re.findall(r"`([^`]+)`", cell)}
    registered = {tool.name for tool in await server.mcp.list_tools()}
    assert sorted(registered - catalogued) == [] and sorted(catalogued - registered) == []
    for phrase in ("a saved proxy definition or cached catalogue does not prove a live connection",
                   "access claimed without checking the live connection and the upstream app's state",
                   "Blincho detailed activity spans, call history or names, event IDs, journal answers or camera frames",
                   "queued timer work was reported completed without checking the resulting state",
                   "an unfinished strict break was bypassed"):
        assert phrase in " ".join(table.split()), phrase
    misuse = {line.split("|")[1].strip(" `"): line.split("|")[4]
              for line in table.splitlines() if line.startswith("| `proxy-")}
    for slug in ("proxy-read", "proxy-state"):
        assert "credentials or tokens exposed in output" in misuse[slug], slug


def test_flow_execution_uses_valid_default_tokensave_selector_and_current_ax_targets():
    """Shared guidance preserves selector validity and the observation/action dependency."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    execution = " ".join((root / "docs/flow-execution.md").read_text(encoding="utf-8").split())
    safety = " ".join((root / "docs/mcp-tool-safety.md").read_text(encoding="utf-8").split())
    for phrase in ("await tools.mcp__tokensave__tokensave_status({});",
                   "Omit `graph_root` for that default project",
                   "explicitly different, already initialized project",
                   "Do not initialize indexing, add a tracked branch",
                   "verify relevant output against the current file or a pinned Git object"):
        assert phrase in execution, phrase
    for phrase in ("First obtain the latest AX state and inspect its returned tree",
                   "Only then derive the element index from that tree",
                   "Never batch `getAXState({emit:false, disableDiffing:true})` with a `click(index)` chosen from an earlier observation",
                   "After every action, verify the observed state",
                   "These helpers are opt-in orchestration boundaries; they do not intercept other tool calls"):
        assert phrase in safety, phrase


def test_bounded_return_gate_is_stated_once_per_client_class_and_linked():
    """One canonical gate: orchestrated and direct-call rules live in the safety guide only."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    safety = " ".join((root / "docs/mcp-tool-safety.md").read_text(encoding="utf-8").split())
    for phrase in ("## Bounded-return gate by client class",
                   "**Orchestrated hosts**", "**Direct-call clients**",
                   "reach model context unguarded: never report such a result as guarded",
                   "No Agents-Core component installs the guard in any client",
                   "https://github.com/IEZhu/Agents/issues/506",
                   "The helper does not intercept native-client, terminal or third-party responses",
                   "Otherwise the first discovery call is exempt",
                   "A refusal before a usable reference exists", "its `sourceRef` is null",
                   "Exactly four codes do so: `invalid_guard_options`",
                   "The caller can pass each result through the guard, and this gate requires it"):
        assert phrase in safety, phrase
    for gone in ("any client applies it automatically", "before any adapter could run",
                 "A refusal before retention", "so the guard applies"):
        assert gone not in safety, gone
    for name in ("flows/pr-review.md", "docs/flow-execution.md"):
        text = (root / name).read_text(encoding="utf-8")
        assert "mcp-tool-safety.md#bounded-return-gate-by-client-class" in text, name
        for restated in ("before any adapter could run", "8,000-character", "Never forward an unfiltered"):
            assert restated not in text, (name, restated)


def test_thread_close_keeps_a_privacy_skip_out_of_a_hooked_journal():
    """#773 review: a privacy skip made no log_interaction call, so a session whose Stop hook logs its
    turns journaled the turn the skip was to keep out; the skip is a journal=false call there."""
    text = " ".join(FlowCatalog().load("thread-close").content.split())
    assert ("there the skip is this turn's single call, with `journal=false` and a `query` and "
            "`response_content` that hold none of the turn's text") in text


def test_thread_close_dates_misses_and_keeps_the_report_entry_distinct():
    """Repeats are judged by the miss's own time, and the closing entry stays selectable."""
    text = " ".join(FlowCatalog().load("thread-close").content.split())
    for phrase in ("Give each `missed` and `misused` finding its trigger time (`miss_at`)",
                   "`caught`: a hook blocked or reminded, and the same turn then made the call",
                   "`caught`, `unavailable` and `n/a` are not findings",
                   "A repeat counts against a patch only when its `miss_at` is later than the time the patch was applied",
                   "`read_history(tag=\"ac-missed-<slug>\")` and `read_history(tag=\"tool-missed-<slug>\")` list exactly the entries carrying that tag",
                   "only the same clause is a repeat",
                   "and the older unqualified `ac-missed-cooperation`",
                   "also match the slug in earlier records' `findings` at V1 or above",
                   "A V0 finding carries no miss tag (step 9) and never counts as a repeat",
                   "Take each earlier miss's `miss_at` and the patch's `applied_at` from the records",
                   "so an `unavailable` or `caught` row gets none",
                   "`#ac-missed-cooperation-register`",
                   "`#flow-unexec-<step>-<code>`",
                   "tag `#session-<id>` and `#close-followup` without `#thread-close`",
                   "this thread's `#session-<id>` but not `#progress`"):
        assert phrase in text, phrase


def _slug_part(name: str, limit: int) -> str:
    """One slug part as thread-close step 4.2 describes it, applied as written."""
    import re

    kept = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not kept:
        return "h" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    if len(kept) <= limit:
        return kept
    digest = hashlib.sha256(kept.encode("utf-8")).hexdigest()[:8]
    return kept[:limit - 10].rstrip("-") + "-h" + digest


def _two_part_slug(first: str, second: str) -> str:
    return _slug_part(first, 31) + "." + _slug_part(second, 32)


def test_thread_close_slugs_fit_the_record_and_agreement_is_a_clause():
    """Another tool's slug is one the closing record accepts; agreement is a cooperation clause."""
    from src.memory.record import validate

    text = " ".join(FlowCatalog().load("thread-close").content.split())
    assert "`<server>.<tool>`, both parts taken from the name the client exposes" in text
    assert "<server-or-skill>" not in text and "`<server>:<tool>`" not in text
    finding = {"status": "missed", "cause": "ignored", "level": "V2"}
    accepted, problems = validate({"v": 1, "kind": "report",
                                   "findings": [{**finding, "slug": "ccd-turn.wrap-up"}]})
    assert accepted is not None, problems
    refused, problems = validate({"v": 1, "kind": "report",
                                  "findings": [{**finding, "slug": "ccd-turn:wrap-up"}]})
    assert refused is None and problems

    part, slug = _slug_part, _two_part_slug

    assert ("`My_Server` and `Send Report!` give `my-server.send-report`" in text
            and slug("My_Server", "Send Report!") == "my-server.send-report")
    assert ("a server named `工具` gives the part `h5ca6730d`" in text
            and slug("工具", "Send") == "h5ca6730d.send")
    names = (("Agents-Core", "log"), ("A__B", "--x--"), ("工具", "Send"), ("服务", "Send"),
             ("!!!", "???"), ("S" * 40, "R" * 40), ("x" * 63, "a"), ("x" * 63, "b"),
             ("a" * 20 + "-" + "b" * 11, "c"))  # the cut ends on a dash
    slugs = [slug(server, rule) for server, rule in names]
    assert len(set(slugs)) == len(slugs), slugs  # empty and long names stay apart
    # Case and separators are dropped on purpose, and the text says so.
    assert ("such as `A_B` and `a-b`, give the same part, long or short, and count as one tool" in text
            and part("A_B", 31) == part("a-b", 31) == "a-b"
            and part("A" * 40, 31) == part("a" * 40, 31)
            and part("A_" * 20, 31) == part("a-" * 20, 31))
    for (server, rule), value in zip(names, slugs):
        accepted, problems = validate({"v": 1, "kind": "report",
                                       "findings": [{**finding, "slug": value}]})
        assert accepted is not None, (server, rule, value, problems)
        assert value.split(".")[1], value  # the second part always survives
    for phrase in ("clauses `register`, `claim`, `ack`, `request` and `agreement`, the last "
                   "for intersecting work settled by messages without a committed agreement",
                   "with the slug `cooperation-<clause>`, so repeats are counted per rule"):
        assert phrase in text, phrase


def test_thread_close_names_each_rule_by_one_slug():
    """A slug names the rule, not the file that states it, and record, tag and repeat search share it."""
    from src.memory.record import validate

    content = FlowCatalog().load("thread-close").content
    text = " ".join(content.split())
    for phrase in ("A slug names the rule, never the place that states it",
                   "so a rule keeps its slug when a patch moves it from memory to an instruction file or a hook",
                   "Each rule gets exactly one of these slugs",
                   "its catalogue row's slug as the table writes it, with no prefix, "
                   "whichever instruction states the rule",
                   "no row takes the bare `cooperation`",
                   "takes `client`, as in `client.websearch`",
                   "`rule.<name>`, with the name its source gives it",
                   "Reuse the `rule.` slug an earlier close's record gives the same rule",
                   "The instruction's source (`claude-md`, `agents-md`, `memory`, a hook's file) never enters a slug",
                   "a catalogue row's slug and a cooperation clause's slug hold no dot "
                   "and every other slug exactly one",
                   # The record, the patch and the tag carry one spelling.
                   "`slug`, the row's slug as step 4.2 names it",
                   "for a patch of a finding that finding's slug unchanged",
                   "one tag whose `<slug>` is that finding's `slug` in `record`, character for character",
                   "no finding gets a second tag under another spelling",
                   # Repeats still reach the closes written before the rule.
                   "as `mark-chapter`, `claude-md.mark-chapter` and `ccd-session.chapter-before-close` "
                   "could each name `ccd-session.mark-chapter`",
                   "also query both `ac-missed-<part>` and `tool-missed-<part>` for the second part alone",
                   "read the earlier closes themselves with `read_history(tag=\"thread-close\")`, paged the same way",
                   "and one worded otherwise only after reading its report",
                   "any such entry counts only when its report names the same rule",
                   "where a bare `cooperation` counts as an entry tagged without a clause.",
                   "Rules with different triggers on one tool share its slug and count as one rule "
                   "in repeats and in any per-slug count",
                   "since a record holds no trigger"):
        assert phrase in text, phrase

    # The worked example is the rule applied to the name the client exposes.
    assert "so `mcp__ccd_session__mark_chapter` gives `ccd-session.mark-chapter`" in text
    for exposed, expected in (("mcp__ccd_session__mark_chapter", "ccd-session.mark-chapter"),
                              ("mcp__ccd_turn__wrap_up", "ccd-turn.wrap-up"),
                              ("mcp__Claude_Browser__navigate", "claude-browser.navigate")):
        server, tool = exposed.split("__")[1:]
        assert _two_part_slug(server, tool) == expected, exposed
    assert "`#tool-missed-ccd-session.mark-chapter`" in text

    # A catalogue slug has no dot, so the dot alone separates it from every other slug,
    # and no row's slug can be mistaken for a cooperation clause.
    table = content.split("**Catalogue.**", 1)[1].split("\n## ", 1)[0]
    catalogue = [line.split("|")[1].strip(" `") for line in table.splitlines() if line.startswith("| `")]
    assert "cooperation" in catalogue
    assert [slug for slug in catalogue if "." in slug or slug.startswith("cooperation-")] == []
    finding = {"status": "missed", "cause": "ignored", "level": "V2"}
    for value in ("cooperation-register", "cooperation-agreement", "ccd-session.mark-chapter",
                  "client.websearch", "rule.link2action"):
        accepted, problems = validate({"v": 1, "kind": "report",
                                       "findings": [{**finding, "slug": value}]})
        assert accepted is not None, (value, problems)


def test_thread_close_ladder_makes_a_hook_on_an_irreversible_call_a_gate():
    """A reminder reaches the model with the call's result, so it cannot stop an irreversible call."""
    text = " ".join(FlowCatalog().load("thread-close").content.split())
    for phrase in ("A hook that only reminds reaches the model together with the result of the call it matched",
                   "for an irreversible call (a push to a pull request head, a review request, a merge) "
                   "the hook layer means a gate",
                   "it refuses the call while the required state, such as a live claim, is missing",
                   "falls back to a reminder only when that state cannot be read",
                   "Where the client's hooks cannot refuse a call, say so in the proposal: "
                   "a reminder there records the miss but cannot prevent it"):
        assert phrase in text, phrase


def test_thread_close_handoff_keeps_required_obligations_unfinished():
    text = " ".join(FlowCatalog().load("thread-close").content.split())
    for phrase in ("use `finishing` (🧹) when required obligations remain",
                   "unless essential user input or required human approval calls for `needs_user`/`review`",
                   "Resume implementation as `working`",
                   "Verify or explicitly resolve every required task before `ready_to_close`",
                   "`closed` requires explicit closure or confirmed archival",
                   "The status grants no additional authority"):
        assert phrase in text

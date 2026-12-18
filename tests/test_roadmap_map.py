"""The roadmap map: docs/roadmap.md is parsed, every stage comes from a documented rule, only
trusted autodev comments count, the page is self-contained, and the Pages workflow stays
read-only outside its deploy job (docs/roadmap-map.md)."""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import yaml

from scripts import roadmap_map as rm

ROOT = Path(__file__).resolve().parents[1]
ROADMAP = (ROOT / "docs" / "roadmap.md").read_text(encoding="utf-8")
FIXTURE = ROOT / "tests" / "fixtures" / "roadmap_map" / "github.json"
TEMPLATES = ROOT / "scripts" / "templates" / "roadmap-map"
WORKFLOW = ROOT / ".github" / "workflows" / "roadmap-map.yml"
NOW = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)
REPO = "IEZhu/Agents"


def build(source=None):
    roadmap = rm.parse_roadmap(ROADMAP)
    return rm.build_data(roadmap, source or rm.read_fixture(FIXTURE), REPO, NOW, "fixture")


# --- docs/roadmap.md ------------------------------------------------------------------------------

def test_the_document_gives_ten_waves_with_their_dates_and_counts():
    roadmap = rm.parse_roadmap(ROADMAP)
    waves = {wave["id"]: wave for wave in roadmap["waves"]}
    assert list(waves) == [f"W{index}" for index in range(10)]
    assert (waves["W0"]["start"], waves["W0"]["end"], waves["W0"]["planned"]) == ("2026-12-04", "2026-12-12", 8)
    assert (waves["W9"]["start"], waves["W9"]["end"]) == ("2028-01-24", "2028-04-30")
    assert waves["W0"]["title"] == "Hygiene" and waves["W0"]["level"] == "High"
    assert [lead["number"] for lead in waves["W0"]["lead"]][:2] == [640, 620]
    assert waves["W1"]["carried"] == 2
    assert (roadmap["snapshot"], roadmap["open_at_snapshot"], roadmap["rate_per_week"]) == ("2026-12-04", 263, 3.6)
    assert roadmap["notes"] == []


def test_w0_takes_its_named_issues_and_other_waves_their_themes_minus_w0():
    roadmap = rm.parse_roadmap(ROADMAP)
    waves = {wave["id"]: wave for wave in roadmap["waves"]}
    themes = {theme["name"]: theme for theme in roadmap["themes"]}
    w0 = [640, 620, 539, 790, 796, 666, 180, 410]
    assert roadmap["w0"] == w0 and waves["W0"]["issues"] == w0
    cooperation = set(themes["Cooperation between sessions"]["issues"])
    assert set(waves["W1"]["issues"]) == cooperation - set(w0) and len(waves["W1"]["issues"]) == 14
    assert waves["W5"]["themes"] == ["Peer delegation (/2)", "Review lenses"]
    assert len(waves["W7"]["themes"]) == 2 and len(waves["W8"]["themes"]) == 2
    assert waves["W6"]["issues"] == [] and waves["W6"]["themes"] == [] and waves["W6"]["planned"] == 45
    every = [number for wave in roadmap["waves"] for number in wave["issues"]]
    assert len(every) == len(set(every)) == sum(theme["planned"] for theme in roadmap["themes"]) == 263
    assert all(len(theme["issues"]) == theme["planned"] for theme in roadmap["themes"])


def test_the_map_follows_the_text_rather_than_constants():
    text = ROADMAP.replace("| W0 | High | 2026-12-04 to 2026-12-12 |", "| W0 | High | 2026-12-07 to 2026-12-19 |")
    text = text.replace("(#640, #620, #539, #790, #796, #666, #180, #410)", "(#640, #493)")
    text = text.replace("#493, #505, #539,", "#493, #505, #539, #9001,")
    roadmap = rm.parse_roadmap(text)
    waves = {wave["id"]: wave for wave in roadmap["waves"]}
    assert (waves["W0"]["start"], waves["W0"]["end"]) == ("2026-12-07", "2026-12-19")
    assert waves["W0"]["issues"] == [640, 493]
    assert 493 not in waves["W1"]["issues"] and 9001 in waves["W1"]["issues"] and 620 in waves["W1"]["issues"]
    assert any("lists 19 issues" in note for note in roadmap["notes"])


@pytest.mark.parametrize("heading", ["## Waves", "## Themes and coverage", "## What the numbers say"])
def test_a_missing_section_stops_the_build(heading):
    with pytest.raises(rm.RoadmapError):
        rm.parse_roadmap(ROADMAP.replace(heading, "## Renamed"))


# --- stage rules ----------------------------------------------------------------------------------

def pr(number=900, kind="closes", state="open", draft=False, owner_review=""):
    return {"number": number, "kind": kind, "state": state, "draft": draft, "owner_review": owner_review}


@pytest.mark.parametrize(("issue", "links", "stage", "rule"), [
    ({"state": "closed", "state_reason": "not_planned"}, [pr(state="merged")], "dropped", 1),
    ({"state": "closed", "state_reason": "completed"}, [], "done", 2),
    ({"state": "closed", "state_reason": None}, [pr()], "done", 2),
    ({"state": "open", "labels": ["autodev:blocked"]}, [pr(state="merged")], "in_dev", 3),
    ({"state": "open"}, [pr(state="merged"), pr(901, owner_review="its autodev state says complete")], "in_dev", 3),
    ({"state": "open"}, [pr(owner_review="its autodev state says complete")], "waiting_for_owner", 4),
    ({"state": "open"}, [pr(draft=True, owner_review="complete")], "waiting_for_owner", 4),
    ({"state": "open", "labels": ["autodev:in-progress"]}, [pr()], "in_review", 5),
    ({"state": "open"}, [pr(draft=True)], "in_progress", 6),
    ({"state": "open", "labels": ["autodev:in-progress", "autodev:blocked"]}, [], "in_progress", 6),
    ({"state": "open", "labels": ["autodev:blocked", "autodev:next", "autodev:ready"]}, [], "blocked", 7),
    ({"state": "open", "labels": ["autodev:next", "autodev:ready"]}, [], "next", 8),
    ({"state": "open", "labels": ["autodev:ready"]}, [], "ready", 9),
    ({"state": "open", "labels": ["bug"]}, [pr(state="closed")], "queued", 10),
])
def test_the_first_matching_rule_decides(issue, links, stage, rule):
    found, decided = rm.derive_stage(issue, links)
    assert (found, decided["n"]) == (stage, rule)
    assert rm.RULES[rule - 1][2] == stage and decided["text"]


def test_a_part_of_link_never_makes_an_issue_in_dev_but_an_open_one_is_review():
    assert rm.derive_stage({"state": "open"}, [pr(kind="part_of", state="merged")])[0] == "queued"
    assert rm.derive_stage({"state": "open"}, [pr(kind="part_of")])[0] == "in_review"


def test_every_stage_has_a_rule():
    assert sorted({stage for _, _, stage in rm.RULES}) == sorted(rm.STAGES)


@pytest.mark.parametrize(("body", "branch", "expected"), [
    ("Closes #12", "agent/x", {12: "closes"}),
    ("closes: #12, fixes #13 and RESOLVED #14", "agent/x", {12: "closes", 13: "closes", 14: "closes"}),
    ("Fix IEZhu/Agents#15", "agent/x", {15: "closes"}),
    ("Fixes#16 and refs #17", "agent/x", {}),
    ("", "claude/issue-18-short-slug", {18: "closes"}),
    ("", "claude/autodev-19-slug", {19: "closes"}),
    ("", "claude/issue-20", {20: "closes"}),
    ("", "claude/issues-21-x", {}),
    ("", "agent/issue-22-x", {}),
    ("Part of #23", "agent/x", {23: "part_of"}),
    ("Part of #24. Closes #24", "agent/x", {24: "closes"}),
    ("Closes iezhu/agents#25", "agent/x", {25: "closes"}),
    ("Refs #28", "claude/issue-28-slice", {28: "part_of"}),
    ("Part of #29", "claude/issue-29-slice", {29: "part_of"}),
    ("Refs #30. Closes #30", "claude/issue-30-x", {30: "closes"}),
    ("Refs #31", "agent/x", {}),
    ("Fixes someone/other#26 and part of someone/other#27", "agent/x", {}),
    ("Closes #1234567890", "agent/x", {}),
    ("Closes #" + "9" * 5000, "claude/issue-" + "9" * 5000 + "-x", {}),
])
def test_pull_requests_link_issues_by_keyword_branch_or_part_of(body, branch, expected):
    links = rm.link_pulls([{"number": 900, "body": body, "head": {"ref": branch}}], REPO)
    assert {issue: found[0]["kind"] for issue, found in links.items()} == expected


# --- autodev comments -----------------------------------------------------------------------------

@pytest.mark.parametrize(("association", "body", "expected"), [
    ("OWNER", "<!-- autodev -->\nstarted", True),
    ("MEMBER", "<!-- autodev -->", True),
    ("COLLABORATOR", "<!-- autodev -->\r\nstarted", True),
    ("CONTRIBUTOR", "<!-- autodev -->\nstarted", False),
    ("NONE", "<!-- autodev -->\nstarted", False),
    ("OWNER", "Quoting: <!-- autodev -->\nstarted", False),
    ("OWNER", "<!-- autodev --> started", False),
    ("OWNER", None, False),
])
def test_only_marked_comments_by_members_are_trusted(association, body, expected):
    assert rm.trusted({"author_association": association, "body": body}) is expected


@pytest.mark.parametrize(("line", "error"), [
    ('<!-- autodev:state {"head": "abc", rounds: 1} -->', "state JSON"),
    ('<!-- autodev:state ["not", "an", "object"] -->', "not an object"),
    ('<!-- autodev:state {"rounds": 1}', "does not end"),
])
def test_a_malformed_state_is_unreadable_and_never_raises(line, error):
    state = rm.parse_state(f"<!-- autodev -->\n{line}\nGATE x")
    assert state["unreadable"] is True and error in state["error"]


def test_a_state_comment_yields_its_fields_and_gate_and_kit_lines():
    body = ('<!-- autodev -->\n<!-- autodev:state {"head": "4f2a9c1", "next_attempt": "2026-12-06T14:00:00Z", '
            '"rounds": 2, "review_status": "complete_with_followups", "findings": {"high": 1}} -->\n'
            "GATE five_hour 0.12 seven_day 0.31: go\nkit: agents-core 26.12.05\n")
    event = rm.classify_comment({"id": 1, "body": body, "issue_url": f"https://api.github.com/repos/{REPO}/issues/823",
                                 "html_url": f"https://github.com/{REPO}/pull/823#issuecomment-1",
                                 "updated_at": "2026-12-06T11:00:00Z"}, REPO)
    assert event["kind"] == "state" and event["number"] == 823
    assert event["state"] == {"unreadable": False, "head": "4f2a9c1", "next_attempt": "2026-12-06T14:00:00Z",
                              "rounds": 2, "review_status": "complete_with_followups", "findings": "high 1"}
    assert event["gate"].startswith("GATE five_hour") and event["kit"] == "kit: agents-core 26.12.05"
    assert rm.owner_review(event, None, "4f2a9c1d7e5b3a8f").endswith("complete_with_followups")
    # A later push leaves the recorded head behind: that head's completion says nothing about the new one.
    assert rm.owner_review(event, None, "0123456789abcdef") == ""
    assert rm.owner_review(event, None, None) == ""


def test_a_comment_without_a_state_block_is_read_by_its_headline_and_gate_line():
    body = ("<!-- autodev -->\n**Claude autodev (cloud)** · waiting for the owner\n\n"
            "Branch: `claude/issue-640-list-limits` · head `1a8460268c64fab24a6fdbcb5532a232dd98ea93`\n\n"
            "Gate: five_hour 0.05, seven_day 0.07 (max 0.07).\n")
    event = rm.classify_comment({"id": 2, "body": body}, REPO)
    assert (event["kind"], event["headline"], event["branch"]) == ("note", "waiting for the owner",
                                                                   "claude/issue-640-list-limits")
    assert event["head"].startswith("1a84602") and event["gate"].startswith("Gate: five_hour")
    head = "1a8460268c64fab24a6fdbcb5532a232dd98ea93"
    assert rm.owner_review(None, event, head) and not rm.owner_review({"state": {"unreadable": True}}, event, head)
    assert rm.owner_review(None, event, "ffff460268c64fab24a6fdbcb5532a232dd98ea93") == ""
    assert rm.owner_review(None, dict(event, head=""), head) == ""


def test_a_selection_comment_keeps_its_score_table():
    body = "<!-- autodev -->\n<!-- autodev:selection -->\n| Issue | Score |\n|---|---|\n| #782 | 0.81 |\n\nTaking #782."
    event = rm.classify_comment({"id": 3, "body": body}, REPO)
    assert event["kind"] == "selection" and event["table"] == [["Issue", "Score"], ["#782", "0.81"]]


# --- the fixture build ----------------------------------------------------------------------------

def test_the_fixture_build_gives_each_case_its_stage_and_rule():
    data = build()
    issues = data["issues"]
    stage = {number: (issues[str(number)]["stage"], issues[str(number)]["rule"]["n"]) for number in
             (640, 620, 539, 410, 797, 782, 802, 697, 808, 633, 739, 679, 738, 724, 666, 180, 493)}
    assert stage == {640: ("in_dev", 3), 620: ("next", 8), 539: ("ready", 9), 410: ("in_progress", 6),
                     797: ("in_review", 5), 782: ("waiting_for_owner", 4), 802: ("blocked", 7),
                     697: ("in_progress", 6), 808: ("queued", 10), 633: ("ready", 9), 739: ("done", 2),
                     679: ("in_review", 5), 738: ("in_review", 5), 724: ("in_dev", 3), 666: ("done", 2),
                     180: ("dropped", 1), 493: ("queued", 10)}
    assert issues["640"]["prs"][0]["released"] is True and issues["724"]["prs"][0]["released"] is False
    assert issues["808"]["prs"][0]["link"] == "part_of"
    assert [pull["number"] for pull in issues["620"]["prs"]] == [832]  # #794 merged before the lookback window
    assert issues["738"]["prs"][0]["autodev"]["unreadable"] is True
    assert issues["679"]["prs"][0]["autodev"] is None  # the complete state there is not trusted
    assert issues["739"]["close_report"]["number"] == 826
    assert [risk["number"] for risk in issues["633"]["risks"]] == [825] and issues["640"]["risks"] == []
    assert data["promotion"]["number"] == 830
    assert [issue["number"] for issue in data["unplaced"]] == [818, 819, 825]
    assert sum(data["counts"]["mapped"].values()) == 263
    assert {wave["id"]: sum(wave["counts"].values()) for wave in data["waves"]}["W6"] == 0
    autodev = data["autodev"]
    assert [report["number"] for report in autodev["close_reports"]] == [826]
    assert [risk["number"] for risk in autodev["risks"]] == [825]
    assert autodev["step"]["step"] == "state" and autodev["latest"]["number"] == 823
    assert autodev["trusted_comments"] == 4 and autodev["selections"][0]["number"] == 782


def closed_pull(number, closed_at, body, merged=True):
    return {"number": number, "title": "t", "state": "closed", "draft": False, "body": body,
            "html_url": f"https://github.com/{REPO}/pull/{number}", "base": {"ref": "dev"},
            "head": {"ref": "agent/x", "repo": {"full_name": REPO}}, "merged_at": closed_at if merged else None,
            "closed_at": closed_at, "updated_at": closed_at, "labels": []}


def test_a_merge_before_the_snapshot_still_delivers_an_open_issue():
    source = rm.read_fixture(FIXTURE)
    source["closed_pulls"] += [closed_pull(950, "2026-11-20T10:00:00Z", "Closes #493"),
                               closed_pull(951, "2026-08-01T10:00:00Z", "Closes #505")]
    issues = build(source)["issues"]
    assert (issues["493"]["stage"], issues["493"]["rule"]["n"]) == ("in_dev", 3)
    assert issues["493"]["prs"][0]["released"] is True
    # Older than the lookback, a merge is no longer read: the issue stays where its labels put it.
    assert issues["505"]["stage"] == "queued" and issues["505"]["prs"] == []


def test_a_completed_review_of_an_older_head_does_not_wait_for_the_owner():
    source = rm.read_fixture(FIXTURE)
    for pull in source["open_pulls"]:
        if pull["number"] == 823:
            pull["head"]["sha"] = "5e0b1d2c3a4f5e6d7c8b9a0f1e2d3c4b5a6f7e8d"
    issue = build(source)["issues"]["782"]
    assert (issue["stage"], issue["rule"]["n"]) == ("in_review", 5)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own function")
def test_the_stacked_bars_count_every_stage_once():
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    function = re.search(r"  function barParts\(counts\) \{.*?\n  \}", script, re.S).group(0)
    # Powers of two: the sum of the segments shows which stages were counted, and how often.
    counts = {stage: 2 ** index for index, stage in enumerate(rm.STAGES)}
    run = f"{function}\nprocess.stdout.write(JSON.stringify(barParts({json.dumps(counts)})));"
    parts = json.loads(subprocess.run(["node", "-e", run], capture_output=True, text=True, check=True).stdout)
    assert sum(count for _, count in parts) == sum(counts.values())
    assert dict(parts)["wm-bar-dropped"] == counts["dropped"]
    assert ".wm-bar-dropped {" in (TEMPLATES / "map.css").read_text(encoding="utf-8")


def test_a_close_report_title_with_an_oversized_number_names_no_issue():
    assert rm.CLOSE_REPORT_TITLE.match("Close report: #739 valid").group(1) == "739"
    assert rm.CLOSE_REPORT_TITLE.match("Close report: #0000007390 oversized") is None


def test_a_deeply_nested_state_is_unreadable_and_never_raises():
    state = rm.parse_state("<!-- autodev -->\n<!-- autodev:state " + "[" * 100000 + " -->")
    assert state == {"unreadable": True, "error": "state JSON is nested too deeply"}


def test_no_account_login_reaches_the_data_or_the_fixture():
    source = rm.read_fixture(FIXTURE)
    for name in rm.PAGE_BOUNDS:
        for item in source[name]:
            item["user"] = {"login": "login-must-not-leak", "id": 1}
            if "head" in item:
                item["head"]["user"] = {"login": "login-must-not-leak"}
    for answer in source["check_runs"].values():
        for run in answer["check_runs"]:
            run["app"]["owner"] = {"login": "login-must-not-leak"}
    data = build(source)
    # The reviews were read, since #835 is listed, but not their authors.
    assert [pull["number"] for pull in data["owner_pulls"]] == [835]
    text = json.dumps(data)
    assert "login-must-not-leak" not in text and '"login"' not in text and rm.COPILOT_REVIEWER not in text
    # The fixture's only login is the Copilot review bot's, which the readiness rule matches.
    logins = re.findall(r'"login":\s*"([^"]*)"', FIXTURE.read_text(encoding="utf-8"))
    assert set(logins) == {rm.COPILOT_REVIEWER}


def test_the_offline_build_writes_a_self_contained_site(tmp_path):
    assert rm.main(["--fixture", str(FIXTURE), "--out", str(tmp_path / "site")]) == 0
    names = sorted(path.name for path in (tmp_path / "site").iterdir())
    assert names == ["data.json", "favicon.svg", "index.html", "map.css", "map.js"]
    data = json.loads((tmp_path / "site" / "data.json").read_text(encoding="utf-8"))
    assert data["schema"] == 1 and data["mode"] == "fixture" and data["generated_at"] == "2026-12-06T12:00:00Z"


def test_a_broken_roadmap_fails_the_build_without_writing(tmp_path, capsys):
    broken = tmp_path / "roadmap.md"
    broken.write_text("# Roadmap\n\nNo status line.\n", encoding="utf-8")
    assert rm.main(["--fixture", str(FIXTURE), "--roadmap", str(broken), "--out", str(tmp_path / "site")]) == 1
    assert "snapshot date" in capsys.readouterr().err and not (tmp_path / "site").exists()


# --- the checkout the site is built from (#969) ---------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "PATH": os.environ.get("PATH", "")}
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args],
                          capture_output=True, text=True, check=True, env=env).stdout.strip()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git to make a checkout")
def test_the_build_names_the_branch_and_commit_of_its_checkout(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    commit = _git(repo, "rev-parse", "HEAD")
    assert rm.read_checkout(repo) == {"branch": "dev", "commit": commit}
    # A tag of the same name leaves the branch's name as it is (git's --short would say heads/dev).
    _git(repo, "tag", "dev")
    assert rm.read_checkout(repo) == {"branch": "dev", "commit": commit}
    _git(repo, "checkout", "-q", "-b", "agent/a.b_c-1")
    assert rm.read_checkout(repo) == {"branch": "agent/a.b_c-1", "commit": commit}
    # An inherited GIT_DIR, as a build started from a Git hook has, does not point the read elsewhere.
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    _git(other, "checkout", "-q", "-b", "elsewhere")
    _git(other, "commit", "-q", "--allow-empty", "-m", "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert rm.read_checkout(repo) == {"branch": "agent/a.b_c-1", "commit": commit}
    monkeypatch.delenv("GIT_DIR")
    # A detached checkout has a commit and no branch; a name with other characters is left out.
    _git(repo, "checkout", "-q", "--detach")
    assert rm.read_checkout(repo) == {"branch": None, "commit": commit}
    _git(repo, "checkout", "-q", "-b", "odd+name")
    assert rm.read_checkout(repo) == {"branch": None, "commit": commit}


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git to make a checkout")
def test_a_checkout_without_a_commit_or_a_repository_of_its_own_names_nothing(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert rm.read_checkout(plain) is None
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q")
    assert rm.read_checkout(empty) is None
    # A tree inside another repository's working tree, such as an unpacked copy, is not that repository,
    # nor is it when it holds a .git that is not a repository.
    _git(empty, "commit", "-q", "--allow-empty", "-m", "first")
    inner = empty / "copy"
    inner.mkdir()
    assert rm.read_checkout(empty) is not None and rm.read_checkout(inner) is None
    (inner / ".git").mkdir()
    assert rm.read_checkout(inner) is None


@pytest.mark.parametrize("failure", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 10),
                                     ValueError("undecodable output")])
def test_without_git_the_build_names_nothing_and_goes_on(tmp_path, monkeypatch, failure):
    calls = []

    def refuse(*args, **kwargs):
        calls.append(kwargs)
        raise failure
    monkeypatch.setattr(rm.subprocess, "run", refuse)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    assert rm.read_checkout(root) is None
    # Each git call is bounded in time, decodes any bytes, runs without the caller's GIT_* variables
    # and stops its search at the checkout.
    ceiling = {"GIT_CEILING_DIRECTORIES": os.path.dirname(os.path.realpath(root))}
    assert calls and all(call["timeout"] == rm.GIT_TIMEOUT_SECONDS and call["errors"] == "replace"
                         and {name: value for name, value in call["env"].items() if name.startswith("GIT_")}
                         == ceiling for call in calls)
    assert rm.main(["--fixture", str(FIXTURE), "--out", str(tmp_path / "site")]) == 0
    data = json.loads((tmp_path / "site" / "data.json").read_text(encoding="utf-8"))
    assert data["built_from"] is None


@pytest.mark.parametrize("commit, recorded", [("ab" * 20, True), ("ab" * 32, True), ("ab" * 25, False),
                                              ("AB" * 20, False)])
def test_a_commit_of_either_object_format_is_recorded(tmp_path, monkeypatch, commit, recorded):
    def answer(argv, **kwargs):
        out = commit if "rev-parse" in argv else "refs/heads/dev"
        return subprocess.CompletedProcess(argv, 0, stdout=out + "\n", stderr="")
    monkeypatch.setattr(rm.subprocess, "run", answer)
    (tmp_path / ".git").mkdir()
    expected = {"branch": "dev", "commit": commit} if recorded else None
    assert rm.read_checkout(tmp_path) == expected


@pytest.mark.parametrize("answer, expected", [
    ((0, "refs/heads/dev"), {"branch": "dev", "commit": "ab" * 20}),
    ((1, ""), {"branch": None, "commit": "ab" * 20}),
    ((0, "refs/remotes/origin/dev"), {"branch": None, "commit": "ab" * 20}),
    ((128, ""), None),
    (subprocess.TimeoutExpired("git", 10), None),
])
def test_only_a_detached_head_gives_a_commit_without_a_branch(tmp_path, monkeypatch, answer, expected):
    # The commit reads; then the branch read answers a branch, a detached HEAD (exit 1 under
    # --quiet), a ref that is no branch, a git error or a time-out. Only the errors drop the commit.
    def run(argv, **kwargs):
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="ab" * 20 + "\n", stderr="")
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, answer[0], stdout=answer[1] + "\n", stderr="")
    monkeypatch.setattr(rm.subprocess, "run", run)
    (tmp_path / ".git").mkdir()
    assert rm.read_checkout(tmp_path) == expected


def test_the_page_applies_the_scripts_branch_and_commit_patterns():
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    body = re.search(r"  function builtFrom\(.*?\n  \}", script, re.S).group(0)
    assert f"/^{rm.COMMIT_ID.pattern}$/" in body and f"/^{rm.BRANCH_NAME.pattern}$/" in body


def test_the_site_records_the_checkout_it_was_built_from(tmp_path, monkeypatch):
    built = {"branch": "dev", "commit": "1a777d737c3d88a26121a2125ff05888e197c3e5"}
    monkeypatch.setattr(rm, "read_checkout", lambda root=rm.ROOT: dict(built))
    assert rm.main(["--fixture", str(FIXTURE), "--out", str(tmp_path / "site")]) == 0
    data = json.loads((tmp_path / "site" / "data.json").read_text(encoding="utf-8"))
    assert data["built_from"] == built


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_page_names_the_branch_and_commit_beside_the_build_time():
    commit = "1a777d737c3d88a26121a2125ff05888e197c3e5"
    cases = {"branch": {"branch": "dev", "commit": commit}, "detached": {"branch": None, "commit": commit},
             "odd": {"branch": "odd+name", "commit": commit}, "number": {"branch": 5, "commit": commit},
             "sha256": {"branch": "dev", "commit": "ab" * 32}, "none": None,
             "bad": {"branch": "dev", "commit": "1a777d7"}, "missing": "absent"}
    run = _page_functions("builtFrom") + f"""
const cases = {json.dumps(cases)};
const out = {{}};
for (const [name, built] of Object.entries(cases)) out[name] = builtFrom(built === "absent" ? {{}} : {{ built_from: built }});
process.stdout.write(JSON.stringify(out));"""
    result = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert result == {"branch": "built from dev at 1a777d7", "detached": "built from commit 1a777d7",
                      "odd": "built from commit 1a777d7", "number": "built from commit 1a777d7",
                      "sha256": "built from dev at abababa", "none": "", "bad": "", "missing": ""}
    # The Map's summary line and the sync chip's tooltip are where it shows, beside the build time.
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert re.search(r"const built = builtFrom\(data\);\n    if \(built\) ids\.push\(built\);\n"
                     r"    ids\.push\(`data \$\{stamp\(data\.generated_at\)\}`\);", script)
    assert re.search(r"chip\.title = `Read from GitHub at \$\{stamp\(data\.generated_at\)\}\$\{built \?", script)


# --- the page -------------------------------------------------------------------------------------

def test_the_page_loads_only_its_own_files_under_a_strict_policy():
    html = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
    for directive in ("default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'",
                      "base-uri 'none'"):
        assert directive in policy
    assert "unsafe" not in policy
    assert not re.search(r"""(?:src|href)=["'](?:https?:)?//""", html)
    assert "<style" not in html and not re.search(r"<script>|<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\sstyle=|\son[a-z]+=", html)
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    assert "@import" not in css and not re.search(r"url\((?!#)", css)


def test_the_script_sets_untrusted_text_as_text_only():
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                 "setAttribute(\"style\"", ".style."):
        assert sink not in script
    assert "fetch(\"data.json\"" in script and script.count("fetch(") == 1


def test_the_page_copies_the_web_ui_tokens_and_components():
    ui = (ROOT / "src" / "daemon" / "flows_ui.html").read_text(encoding="utf-8")
    start = ui.index(":root {\n  color-scheme: light;")
    end = ui.index("}\n", ui.index(':root[data-theme="dark"] {')) + 2
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    assert ui[start:end] in css, "refresh the token blocks of map.css from src/daemon/flows_ui.html"
    for selector in (".wm-summary {", ".wm-progress {", ".wm-tile {", ".wm-node {", ".wm-disc {", ".wm-detail {",
                     '[data-status="planned"] > .wm-disc', ".diagram .step.lit", ".card {", ".chip {", "#chips {"):
        assert selector in css
    html = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    for symbol in ("wm-i-check", "wm-i-dot", "wm-i-goal", "wm-i-risk2", "wm-i-slash", "wm-i-replaced", "wm-hatch",
                   "wm-ready"):
        assert f'id="{symbol}"' in html
    assert 'data-theme="auto"' in html and 'data-theme="light"' in html and 'data-theme="dark"' in html


# --- GitHub reads ---------------------------------------------------------------------------------

class FakeResponse(io.BytesIO):
    def __init__(self, body, link=""):
        super().__init__(json.dumps(body).encode())
        self.headers = {"Link": link}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


PUBLIC = {"private": False, "visibility": "public"}


def endless(request, timeout):
    """Every page holds old items and names a next page, every open pull request into dev is one the
    map checks, and no answer about one holds everything: the worst case for the bounds."""
    url = request.full_url
    if url == f"{rm.API}/repos/{REPO}":
        return FakeResponse(PUBLIC)
    if "/check-runs?" in url:
        return FakeResponse({"total_count": 101, "check_runs": []})
    found = re.search(r"[?&]page=(\d+)", url)
    page = int(found.group(1)) if found else 1
    following = re.sub(r"([?&])page=\d+", "", url) + f"&page={page + 1}"
    if "/pulls?" in url and "state=open" in url:
        # Four candidates a page, so the open pull requests read hold more than the map checks.
        items = [open_pull(page * 10 + index, f"{page * 10 + index:040x}") for index in range(4)]
    else:
        items = [{"number": page, "updated_at": "2026-12-06T00:00:00Z", "body": "", "labels": []}]
    return FakeResponse(items, f'<{following}>; rel="next"')


def test_a_live_run_stays_under_its_request_budget_and_reports_truncation():
    github = rm.GitHub("token", opener=endless)
    data = rm.read_live(github, REPO, "2026-12-04", NOW)
    # The repository twice, every list at its bound, and two reads for each pull request checked.
    assert data["requests"] == 2 + sum(rm.PAGE_BOUNDS.values()) + 2 * rm.OWNER_PULL_CANDIDATES <= rm.MAX_REQUESTS == 40
    checked = [23, 22, 21, 20, 13, 12]  # the six of the eight with the highest numbers: all updated at once
    assert sorted(data["reviews"], key=int, reverse=True) == [str(number) for number in checked]
    # Every list was cut, the one-page lists included: no page here holds a promotion to stop at; and
    # so was every answer about a checked pull request.
    assert set(data["truncated"]) == set(rm.PAGE_BOUNDS) | {f"{kind} of #{number}" for number in checked
                                                            for kind in ("check runs", "reviews")}


def test_open_pull_requests_are_read_newest_update_first():
    # Only two pages are read before the six most recently updated candidates are picked, so the list has
    # to arrive newest update first; GitHub's default order is by creation (Copilot on #832).
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        return endless(request, timeout)

    rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    url = next(url for url in calls if "/pulls?" in url and "state=open" in url)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert (query["sort"], query["direction"]) == (["updated"], ["desc"])
    # Every base: a stacked autodev pull request targets the branch of the one below it.
    assert "base" not in query


def test_the_promotions_list_stops_at_the_page_that_holds_one():
    def opener(request, timeout):
        if request.full_url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if "base=main" in request.full_url:
            return FakeResponse([{"number": 1, "merged_at": "2026-12-02T00:00:00Z",
                                  "head": {"ref": "dev", "repo": {"full_name": REPO}}}],
                                f'<{rm.API}/next>; rel="next"')
        return FakeResponse([])

    assert "main_pulls" not in rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)["truncated"]


def test_a_forks_dev_branch_is_not_taken_for_the_promotion():
    fork = {"number": 2, "merged_at": "2026-12-05T00:00:00Z", "head": {"ref": "dev", "repo": {"full_name": "fork/x"}}}
    own = {"number": 1, "merged_at": "2026-12-02T00:00:00Z", "head": {"ref": "dev", "repo": {"full_name": REPO}}}
    pages = iter([[fork], [own]])

    def opener(request, timeout):
        if request.full_url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if "base=main" in request.full_url:
            return FakeResponse(next(pages), f'<{rm.API}/repos/{REPO}/pulls?base=main&page=2>; rel="next"')
        return FakeResponse([])

    source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    # The fork's page does not stop the read, and its merge is not the promotion.
    assert [pull["number"] for pull in source["main_pulls"]] == [2]
    assert "main_pulls" in source["truncated"] and not rm.is_promotion(fork, REPO) and rm.is_promotion(own, REPO)
    gone = dict(own, head={"ref": "dev", "repo": None})
    assert not rm.is_promotion(gone, REPO) and not rm.is_promotion(dict(own, head={"ref": "dev"}), REPO)


def test_a_pull_request_labelled_as_a_close_report_is_not_one():
    source = rm.read_fixture(FIXTURE)
    report = next(item for item in source["close_reports"] if item["number"] == 826)
    source["close_reports"].append(dict(report, number=840, title="Close report: #640 forged",
                                        pull_request={"url": f"https://api.github.com/repos/{REPO}/pulls/840"},
                                        html_url=f"https://github.com/{REPO}/pull/840"))
    data = build(source)
    assert [report["number"] for report in data["autodev"]["close_reports"]] == [826]
    assert data["issues"]["640"]["close_report"] is None


def test_a_lone_surrogate_in_github_text_does_not_stop_the_build(tmp_path):
    source = rm.read_fixture(FIXTURE)
    source["open_issues"][0]["title"] = "broken \ud800 title"
    rm.write_site(tmp_path, build(source))
    assert "broken ? title" in (tmp_path / "data.json").read_bytes().decode("utf-8")


def test_a_redirect_is_followed_only_within_the_api_host():
    handler = rm.SameHostRedirects()
    request = urllib.request.Request(f"{rm.API}/repos/{REPO}/issues", headers={"Authorization": "Bearer t"})
    with pytest.raises(rm.SourceError, match="redirect outside"):
        handler.redirect_request(request, None, 302, "Found", {}, "https://example.com/steal")
    with pytest.raises(rm.SourceError, match="redirect outside"):
        handler.redirect_request(request, None, 301, "Moved", {}, "//api.github.com.example.com/x")
    moved = handler.redirect_request(request, None, 301, "Moved", {}, "/repositories/1/issues")
    assert moved.full_url == f"{rm.API}/repositories/1/issues"


def test_a_followed_redirect_counts_against_the_request_budget():
    github = rm.GitHub("token", max_requests=2)
    handler = next(h for h in github.opener.__self__.handlers if isinstance(h, rm.SameHostRedirects))
    request = urllib.request.Request(f"{rm.API}/repos/{REPO}/issues", headers={"Authorization": "Bearer t"})
    handler.redirect_request(request, None, 301, "Moved", {}, "/repositories/1/issues")
    handler.redirect_request(request, None, 301, "Moved", {}, "/repositories/1/issues")
    assert github.requests == 2
    with pytest.raises(rm.SourceError, match="budget"):
        handler.redirect_request(request, None, 301, "Moved", {}, "/repositories/1/issues")


def test_the_client_never_sends_the_token_elsewhere_and_stops_at_its_budget():
    github = rm.GitHub("token", opener=lambda request, timeout: FakeResponse([], '<https://example.com/x>; rel="next"'))
    with pytest.raises(rm.SourceError, match="outside"):
        github.pages("/repos/o/r/issues", {}, 3)
    capped = rm.GitHub("token", max_requests=2, opener=endless)
    with pytest.raises(rm.SourceError, match="budget"):
        capped.pages("/repos/o/r/issues", {}, 5)


@pytest.mark.parametrize("about", [{"private": True, "visibility": "private"},
                                   {"private": False, "visibility": "internal"}, {}])
def test_a_repository_that_is_not_public_is_refused_before_anything_is_read(about):
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        return FakeResponse(about)

    with pytest.raises(rm.SourceError, match="not a public repository"):
        rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    assert calls == [f"{rm.API}/repos/{REPO}"]


def test_a_repository_that_stops_being_public_during_the_reads_is_refused():
    answers = iter([PUBLIC] + [[]] * len(rm.PAGE_BOUNDS) + [{"private": True, "visibility": "private"}])

    with pytest.raises(rm.SourceError, match="not a public repository"):
        rm.read_live(rm.GitHub("token", opener=lambda request, timeout: FakeResponse(next(answers))),
                     REPO, "2026-12-04", NOW)


def test_closed_pull_requests_stop_paging_once_older_than_the_snapshot():
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        return FakeResponse([{"number": 1, "updated_at": "2026-12-01T00:00:00Z"}], '<https://api.github.com/next>; rel="next"')

    items, more = rm.GitHub("token", opener=opener).pages(
        "/repos/o/r/pulls", {}, 3, stop=lambda page: any(p["updated_at"] < "2026-12-04" for p in page))
    assert (len(calls), more, len(items)) == (1, False, 1)


# --- pull requests waiting for the owner ------------------------------------------------------------

READY = "35a7c9e1f3b5d7a9c1e3f5b7d9a1c3e5f7b9d1a3"  # the fixture's #835, whose head waits for the owner
SHA840, SHA841 = "40" * 20, "41" * 20


def open_pull(number, sha, body="", updated="2026-12-06T10:00:00Z", **changes):
    """An open pull request into dev from this repository's own branch, as the pulls list gives it."""
    return {"number": number, "title": f"ci: change {number}", "state": "open", "draft": False, "body": body,
            "html_url": f"https://github.com/{REPO}/pull/{number}",
            "head": {"ref": f"agent/change-{number}", "repo": {"full_name": REPO}, "sha": sha},
            "base": {"ref": "dev"}, "merged_at": None, "closed_at": None, "updated_at": updated, "labels": []} | changes


SHA861, SHA862, SHA863 = "61" * 20, "62" * 20, "63" * 20


def test_a_stacked_pull_request_links_its_issue_in_review():
    # #861 is stacked on the fixture's #822 (into dev), #862 on #861: both reach dev through the stack.
    source = rm.read_fixture(FIXTURE)
    source["open_pulls"] += [open_pull(861, SHA861, body="Closes #790", base={"ref": "agent/claim-revisions"}),
                             open_pull(862, SHA862, body="Closes #796", base={"ref": "agent/change-861"})]
    issues = build(source)["issues"]
    assert (issues["790"]["stage"], issues["790"]["rule"]["n"]) == ("in_review", 5)
    assert issues["790"]["rule"]["text"] == "pull request #861 is open for review, stacked on #822"
    assert [(pull["number"], pull["stacked_on"]) for pull in issues["790"]["prs"]] == [(861, 822)]
    assert issues["796"]["rule"]["text"] == "pull request #862 is open for review, stacked on #861"
    assert [pull["stacked_on"] for pull in issues["797"]["prs"]] == [None]  # #822 itself goes into dev


@pytest.mark.parametrize("base, head_repo", [("agent/not-a-pull-request", REPO), ("agent/fork-branch", REPO),
                                             ("main", REPO)], ids=["unknown-branch", "fork-branch", "into-main"])
def test_a_pull_request_whose_base_reaches_no_pull_request_into_dev_is_not_linked(base, head_repo):
    # A fork's pull request into dev has the head branch agent/fork-branch in the fork, so a base of the
    # same name in this repository is another branch.
    source = rm.read_fixture(FIXTURE)
    fork = open_pull(863, SHA863, head={"ref": "agent/fork-branch", "repo": {"full_name": "someone/Agents"},
                                        "sha": SHA863})
    source["open_pulls"] += [fork, open_pull(861, SHA861, body="Closes #790", base={"ref": base})]
    issues = build(source)["issues"]
    assert issues["790"]["prs"] == [] and issues["790"]["rule"]["n"] != 5


def test_a_stacked_draft_is_in_progress_and_names_the_pull_request_below():
    source = rm.read_fixture(FIXTURE)
    source["open_pulls"].append(open_pull(861, SHA861, body="Closes #790", draft=True,
                                          base={"ref": "agent/claim-revisions"}))
    issue = build(source)["issues"]["790"]
    assert (issue["stage"], issue["rule"]["text"]) == ("in_progress", "pull request #861 is a draft, stacked on #822")


def test_a_promotion_never_stacks_on_a_merge_of_main_back_into_dev():
    # A merge-back has the head main; the promotion into main that follows is not stacked on it.
    source = rm.read_fixture(FIXTURE)
    back = open_pull(864, SHA861, head={"ref": "main", "repo": {"full_name": REPO}, "sha": SHA861})
    promotion = open_pull(865, SHA862, body="Closes #790", base={"ref": "main"},
                          head={"ref": "dev", "repo": {"full_name": REPO}, "sha": SHA862})
    source["open_pulls"] += [back, promotion]
    assert rm.pulls_toward_dev(source["open_pulls"], REPO).get(865, "absent") == "absent"
    assert build(source)["issues"]["790"]["prs"] == []


def test_a_stacked_pull_request_never_waits_for_the_owner():
    # The fixture's #823 has a complete autodev state for its head: into dev, its issue waits for the
    # owner; stacked on #822, it waits for #822 and its issue is in review.
    source = rm.read_fixture(FIXTURE)
    assert build(copy.deepcopy(source))["issues"]["782"]["stage"] == "waiting_for_owner"
    for pull in source["open_pulls"]:
        if pull["number"] == 823:
            pull["base"] = {"ref": "agent/claim-revisions"}
    issue = build(source)["issues"]["782"]
    assert (issue["stage"], issue["rule"]["text"]) == ("in_review",
                                                       "pull request #823 is open for review, stacked on #822")


def green_runs(sha):
    """commits/{sha}/check-runs of a head that waits for the owner: every run green, CodeRabbit's too."""
    runs = [{"name": "CodeRabbit", "status": "completed", "conclusion": "success", "head_sha": sha,
             "app": {"slug": "coderabbitai"}},
            {"name": "tests (ubuntu-latest)", "status": "completed", "conclusion": "success", "head_sha": sha,
             "app": {"slug": "github-actions"}},
            {"name": "vulnerability-scan", "status": "completed", "conclusion": "skipped", "head_sha": sha,
             "app": {"slug": "github-actions"}}]
    return {"total_count": len(runs), "check_runs": runs}


def copilot_review(sha, body="## Pull request overview\n\nThe change is small."):
    return {"user": {"login": rm.COPILOT_REVIEWER}, "state": "COMMENTED", "commit_id": sha, "body": body}


def with_ready_pull(source, number, sha, **changes):
    """source plus an open pull request into dev that no issue names and whose head waits for the owner."""
    source["open_pulls"].append(open_pull(number, sha, **changes))
    source["check_runs"][sha] = green_runs(sha)
    source["reviews"][str(number)] = [copilot_review(sha)]
    return source


def listed(source):
    return [pull["number"] for pull in build(source)["owner_pulls"]]


def test_a_ready_pull_request_that_no_issue_names_waits_for_the_owner():
    data = build()
    assert data["owner_pulls"] == [{
        "number": 835, "title": "ci(copilot): sweep after each Documentation run of a pull request",
        "url": f"https://github.com/{REPO}/pull/835", "head": READY,
        "why": "every check passed or was skipped, and both review bots finished on head 35a7c9e"}]
    # #836 is checked too but Copilot reviewed an older head of it; the fixture's other open pull
    # requests are drafts, or name an issue on the map, so they are not checked at all.
    places = rm.issue_places(rm.parse_roadmap(ROADMAP))
    candidates, unchecked = rm.owner_pull_candidates(rm.read_fixture(FIXTURE), places, REPO)
    assert ([pull["number"] for pull in candidates], unchecked) == ([836, 835], 0)
    assert data["source"]["notes"] == []


def _run(runs, name):
    return next(run for run in runs["check_runs"] if run["name"] == name)


# Each changes the answers about a ready head in one way, and says what the refusal names.
READINESS_FAILURES = {
    "a failed check": (lambda runs, reviews: _run(runs, "tests (ubuntu-latest)").update(conclusion="failure"),
                       "concluded failure"),
    "a check in progress": (lambda runs, reviews: _run(runs, "tests (ubuntu-latest)").update(
        status="in_progress", conclusion=None), "is in_progress"),
    "no check run": (lambda runs, reviews: runs.update(total_count=0, check_runs=[]), "no check ran"),
    "more check runs than the page": (lambda runs, reviews: runs.update(total_count=101), "more than the page"),
    "no CodeRabbit run": (lambda runs, reviews: runs.update(
        total_count=2, check_runs=[run for run in runs["check_runs"] if run["name"] != "CodeRabbit"]), "CodeRabbit"),
    "CodeRabbit skipped": (lambda runs, reviews: _run(runs, "CodeRabbit").update(conclusion="skipped"), "CodeRabbit"),
    "CodeRabbit from another app": (lambda runs, reviews: _run(runs, "CodeRabbit").update(
        app={"slug": "github-actions"}), "CodeRabbit"),
    "Copilot on an older head": (lambda runs, reviews: reviews[0].update(commit_id=SHA841), "Copilot"),
    "Copilot with an empty body": (lambda runs, reviews: reviews[0].update(body=" \n"), "Copilot"),
    "no Copilot review": (lambda runs, reviews: reviews.clear(), "Copilot"),
    "another account's review": (lambda runs, reviews: reviews[0].update(user={"login": "someone"}), "Copilot"),
}


@pytest.mark.parametrize("case", sorted(READINESS_FAILURES))
def test_a_pull_request_whose_head_is_not_ready_is_left_out(case):
    change, reason = READINESS_FAILURES[case]
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840)
    assert 840 in listed(copy.deepcopy(source))
    runs, reviews = source["check_runs"][SHA840], source["reviews"]["840"]
    change(runs, reviews)
    assert 840 not in listed(source)
    ready, why = rm.owner_pull_ready(SHA840, runs, reviews)
    assert not ready and reason in why


@pytest.mark.parametrize("changes", [
    {"draft": True},
    {"head": {"ref": "agent/x", "repo": {"full_name": "someone/Agents"}, "sha": SHA840}},
    {"head": {"ref": "agent/x", "repo": None, "sha": SHA840}},
    {"base": {"ref": "main"}},
    {"body": "Closes #640"},
    {"body": "Part of #640"},
    {"head": {"ref": "claude/issue-539-slice", "repo": {"full_name": REPO}, "sha": SHA840}},
    {"body": "Fixes #818"},
    {"head": {"ref": "agent/x", "repo": {"full_name": REPO}, "sha": "../../issues"}},
], ids=["draft", "fork", "deleted-fork", "into-main", "closes-mapped", "part-of-mapped", "branch-of-mapped",
        "closes-unplaced", "malformed-head"])
def test_a_draft_a_fork_or_a_pull_request_an_issue_on_the_map_accounts_for_is_not_checked(changes):
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840, **changes)
    places = rm.issue_places(rm.parse_roadmap(ROADMAP))
    candidates, _ = rm.owner_pull_candidates(source, places, REPO)
    # Not a candidate, so no request is made for it; and its ready answers do not list it either.
    assert 840 not in [pull["number"] for pull in candidates] and 840 not in listed(source)


def test_at_most_six_pull_requests_are_checked_and_the_page_names_the_rest():
    source = rm.read_fixture(FIXTURE)
    for index in range(rm.OWNER_PULL_CANDIDATES + 2):
        with_ready_pull(source, 850 + index, f"{index + 1:040x}", updated=f"2026-12-06T1{index}:00:00Z")
    data = build(source)
    # The six updated most recently, newest first; #835 and #836 and the two oldest added were not checked.
    assert [pull["number"] for pull in data["owner_pulls"]] == [857, 856, 855, 854, 853, 852]
    assert data["source"]["notes"] == [
        "Waiting for you checks only the 6 most recently updated open pull requests into dev that no issue on "
        "the map names; 4 more were not checked."]


def test_a_listed_pull_request_links_only_to_itself_on_github():
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840,
                             html_url=f"https://github.com/{REPO}/issues/640")
    with_ready_pull(source, 841, SHA841, html_url=f"https://example.com/{REPO}/pull/841")
    pulls = {pull["number"]: pull for pull in build(source)["owner_pulls"]}
    assert (pulls[840]["url"], pulls[841]["url"]) == (None, None)
    assert all(set(pull) == {"number", "title", "url", "head", "why"} for pull in pulls.values())


def test_a_live_build_reads_two_answers_for_each_candidate_before_the_last_visibility_check(tmp_path, monkeypatch):
    pulls = [open_pull(840, SHA840), open_pull(841, SHA841, body="Closes #640"),
             open_pull(842, "42" * 20, draft=True)]
    calls = []

    def opener(request, timeout):
        url = request.full_url
        calls.append(url)
        if url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if "/pulls?" in url and "state=open" in url:
            return FakeResponse(pulls)
        if "/check-runs?" in url:
            return FakeResponse(green_runs(SHA840))
        if "/reviews?" in url:
            return FakeResponse([copilot_review(SHA840)])
        return FakeResponse([])

    class Recorded(rm.GitHub):
        def __init__(self, token):
            super().__init__(token, opener=opener)

    monkeypatch.setattr(rm, "GitHub", Recorded)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    assert rm.main(["--repo", REPO, "--out", str(tmp_path), "--now", "2026-12-06T12:00:00Z"]) == 0
    data = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))
    assert [pull["number"] for pull in data["owner_pulls"]] == [840]
    reads = [f"{rm.API}/repos/{REPO}/commits/{SHA840}/check-runs?per_page=100",
             f"{rm.API}/repos/{REPO}/pulls/840/reviews?per_page=100"]
    # #841 closes a mapped issue and #842 is a draft: only #840 costs its two reads.
    assert [url for url in calls if "/check-runs" in url or "/reviews" in url] == reads
    assert calls[-3:] == reads + [f"{rm.API}/repos/{REPO}"] and data["source"]["requests"] == len(calls)


def _page_constants(*names):
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    return "\n".join(re.search(rf"  const {name} = .*?;\n", script, re.S).group(0) for name in names)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_waiting_for_you_shows_the_pull_requests_after_its_issues_as_github_links():
    page = _page_constants("SVG_NS", "GITHUB", "STAGE_WORDS", "STATUS_ICON", "app") + _page_functions(
        "el", "svgEl", "icon", "disc", "safeHref", "link", "text", "issueOf", "renderSlot", "slots")
    run = """
class FakeNode {
  constructor(tag) {
    Object.assign(this, { tagName: tag, childNodes: [], dataset: {}, className: "", textContent: "" });
  }
  appendChild(child) { this.childNodes.push(child); return child; }
  setAttribute(name, value) { this[name] = String(value); }
}
const document = { createElement: (tag) => new FakeNode(tag), createElementNS: (ns, tag) => new FakeNode(tag),
  createTextNode: (value) => ({ textContent: String(value) }) };
""" + page + f"""
app.data = {json.dumps(build())};
// A chip's words are in its last child; a plain span's are its own.
const words = (node) => (node.childNodes.length ? node.childNodes.at(-1) : node).textContent;
const chips = (numbers, pulls) => {{
  const parent = new FakeNode("div");
  const [key, label, ids, rows] = slots(numbers, pulls)[0];
  renderSlot(parent, key, label, ids, rows);
  return parent.childNodes[0].childNodes.slice(1).map((node) => ({{ tag: node.tagName, cls: node.className,
    href: node.href, target: node.target, rel: node.rel, status: node.dataset.status, words: words(node) }}));
}};
const github = link(null, "https://github.com/{REPO}/pull/835", null, "wm-jump");
process.stdout.write(JSON.stringify({{
  both: chips(Object.keys(app.data.issues).map(Number), app.data.owner_pulls), pulls: chips([], app.data.owner_pulls),
  neither: chips([], []), board: slots([])[0][3],
  unsafe: chips([], [{{ number: 840, title: "t", url: "javascript:alert(1)", head: "0", why: "w" }}]),
  github: {{ tag: github.tagName, href: github.href, target: github.target, rel: github.rel }},
}}));"""
    result = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    issue, pull = result["both"]
    assert (issue["href"], issue["words"]) == ("#issue/782", "#782")
    assert (pull["href"], pull["words"]) == (f"https://github.com/{REPO}/pull/835", "PR #835")
    # The element and link attributes of the page's other GitHub links, and the issue chips' class.
    assert {key: pull.get(key) for key in result["github"]} == result["github"]
    assert (pull["tag"], pull["cls"], pull["status"]) == (issue["tag"], issue["cls"], issue["status"])
    assert result["pulls"] == [pull] and result["board"] == []
    assert result["neither"] == [{"tag": "span", "cls": "wm-list-none", "words": "none"}]
    assert result["unsafe"] == [{"tag": "span", "cls": "wm-jump", "status": "validated", "words": "PR #840"}]
    # The map's summary is the one that passes them.
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert re.search(r"lists: slots\(allNumbers\.concat\(.*\), data\.owner_pulls\)", script)


def test_the_waiting_slot_wraps_so_its_pull_requests_stay_visible():
    # The other slots clip what does not fit on one row. Waiting for you lists up to four issues and
    # "and N more", then the pull requests that wait for the owner, which clipping would hide on a
    # desktop width, where the narrow layout's wrapping does not apply (CodeRabbit on #836).
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    rule = re.search(r'\.wm-list\[data-list="you"\] \{([^}]*)\}', css).group(1)
    assert "flex-wrap: wrap" in rule
    # One to three rows by the window's height, the rest scrolling, so a short window keeps the graph's
    # height (CodeRabbit on #845).
    row = "max(24px, calc(26px * var(--k)))"
    assert f"max-height: clamp({row}, 12vh, calc(3 * {row} + 2 * var(--s3)))" in rule
    assert "overflow: hidden auto" in rule
    # Only above the narrow layout, whose less specific .wm-list rule lets every slot grow with the page
    # (Copilot on #845).
    # In the narrow layout every slot, this one included, wraps and grows with the page.
    narrow = re.search(r"@media \(max-width: 760px\) \{\n  #workmap-page.*?\n\}", css, re.S).group(0)
    lists = re.search(r"\.wm-tiles, \.wm-list \{([^}]*)\}", narrow).group(1)
    assert "flex-wrap: wrap" in lists and "overflow: visible" in lists
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", narrow):
        if "wm-list" in selector:
            assert "max-height" not in body and "overflow: hidden" not in body, selector
    # The slot has exactly one rule of its own, and it sits in the wide-layout media block.
    assert len(re.findall(r'\.wm-list\[data-list="you"\] \{', css)) == 1
    assert re.search(r'@media \(min-width: 761px\) \{\s*\.wm-list\[data-list="you"\] \{', css)


# --- the workflow ---------------------------------------------------------------------------------

def load_workflow(path=WORKFLOW):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_the_workflow_is_read_only_outside_its_deploy_job():
    workflow = load_workflow()
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    # checks: read for the check runs on the heads of the pull requests that may wait for the owner.
    assert jobs["build"]["permissions"] == {"checks": "read", "contents": "read", "issues": "read",
                                            "pull-requests": "read"}
    assert jobs["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}
    assert jobs["deploy"]["environment"]["name"] == "github-pages" and jobs["deploy"]["needs"] == "build"
    assert jobs["deploy"]["if"] == "github.ref == 'refs/heads/main'"
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert all(job.get("timeout-minutes") for job in jobs.values())
    triggers = workflow["on"]
    assert triggers["schedule"] == [{"cron": "7,27,47 * * * *"}] and "workflow_dispatch" in triggers
    assert triggers["push"]["branches"] == ["main"] and "docs/roadmap.md" in triggers["push"]["paths"]


def _words(expression: str) -> str:
    return " ".join(expression.split())


def test_the_map_rebuilds_on_the_events_that_change_it():
    # GitHub ran none of the 20-minute slots for six hours on 2026-12-06, so the schedule is a fallback.
    triggers = load_workflow()["on"]
    # edited: the page shows each issue's current title.
    # deleted: a deleted issue leaves the lists, and a deleted pipeline comment can change the state shown.
    assert triggers["issues"]["types"] == ["opened", "edited", "deleted", "closed", "reopened", "labeled", "unlabeled"]
    assert triggers["issue_comment"]["types"] == ["created", "edited", "deleted"]
    assert triggers["workflow_run"] == {"workflows": ["Documentation"], "types": ["completed"]}
    # CodeRabbit's check run often finishes last before a pull request waits for the owner. GitHub starts
    # no workflow for a check run that Actions created, so this never fires on the map's own jobs.
    assert triggers["check_run"] == {"types": ["completed"]}
    # The named workflow exists and runs on every pull request and on pushes to dev and main.
    documentation = load_workflow(ROOT / ".github" / "workflows" / "documentation-quality.yml")
    assert documentation["name"] == "Documentation"
    assert documentation["on"]["pull_request"] == "" and {"dev", "main"} <= set(documentation["on"]["push"]["branches"])


def test_only_a_pipeline_comment_builds_and_a_skipped_run_never_takes_the_pages_group():
    workflow = load_workflow()
    # Both values fold into one line, so no expression relies on a line break inside it.
    assert "\n" not in workflow["jobs"]["build"]["if"] and "\n" not in workflow["concurrency"]["group"]
    condition = _words(workflow["jobs"]["build"]["if"])
    name, slug = rm.CODERABBIT_CHECK
    assert condition.startswith(
        "(github.event_name != 'issue_comment' && github.event_name != 'workflow_run'"
        " && github.event_name != 'check_run')"
        " || (github.event_name == 'workflow_run' && github.event.workflow_run.conclusion != 'cancelled')"
        f" || (github.event_name == 'check_run' && github.event.check_run.name == '{name}'"
        f" && github.event.check_run.app.slug == '{slug}' && github.event.check_run.conclusion == 'success')"
        " || (github.event_name == 'issue_comment' && (")
    # The concurrency group uses the build's own condition: a skipped run gets a group of its own.
    assert _words(workflow["concurrency"]["group"]) == (
        f"${{{{ ({condition}) && format('pages-{{0}}', github.ref) || format('roadmap-map-skip-{{0}}', github.run_id) }}}}")
    # The condition is the script's trust rule: the whole marker line opens the body, as trusted() reads
    # it (the body alone, or the line ending in LF or CRLF), and the author's association.
    assert f"github.event.comment.body == '{rm.MARKER}'" in condition
    prefixes = [json.loads(text) for text in
                re.findall(r"startsWith\(github\.event\.comment\.body, fromJSON\('(\"[^']+\")'\)\)", condition)]
    assert prefixes == [rm.MARKER + "\n", rm.MARKER + "\r\n"]
    for body in [rm.MARKER, prefixes[0] + rm.SELECTION_MARKER, prefixes[1] + "State"]:
        assert rm.trusted({"author_association": "MEMBER", "body": body})
    # A body that only starts like the marker is not the pipeline's, here or in the script.
    assert not rm.trusted({"author_association": "MEMBER", "body": rm.MARKER[:-4] + "icious"})
    associations = re.search(r"fromJSON\('(\[[^']+\])'\)", condition).group(1)
    assert frozenset(json.loads(associations)) == rm.TRUSTED_ASSOCIATIONS
    # The author check is joined with && to the marker check, so a member's ordinary comment builds nothing.
    assert condition.endswith(
        ") && contains(fromJSON('[\"OWNER\", \"MEMBER\", \"COLLABORATOR\"]'), github.event.comment.author_association))")


def test_the_workflow_pins_every_action_and_uses_no_other_secret():
    text = WORKFLOW.read_text(encoding="utf-8")
    uses = re.findall(r"uses:\s*(\S+)(.*)", text)
    assert len(uses) == 5
    for action, comment in uses:
        assert re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", action), action
        assert re.fullmatch(r"\s*# v\d+(?:\.\d+\.\d+)?", comment), comment
    assert "secrets." not in text and "${{ github.token }}" in text
    build_step = next(step for step in load_workflow()["jobs"]["build"]["steps"] if "run" in step)
    assert "scripts/roadmap_map.py" in build_step["run"] and set(build_step["env"]) == {"GITHUB_TOKEN"}


def test_a_workflow_runs_these_tests():
    runners = [path for path in (ROOT / ".github" / "workflows").glob("*.yml")
               if "tests/test_roadmap_map.py" in path.read_text(encoding="utf-8")]
    assert runners


def test_the_fixture_is_a_deep_copy_safe_input():
    source = rm.read_fixture(FIXTURE)
    before = copy.deepcopy(source)
    build(source)
    assert source == before


# --- findings of the 2026-12-06 promotion review ----------------------------------------------------

def test_a_theme_in_a_wave_the_table_lacks_stops_the_build():
    themes = ROADMAP.index("## Themes and coverage")
    row = re.compile(r"^(\| [^|\n]+ \| \d+ \| [^|\n]+ \| )W\d+( \|)", re.M).search(ROADMAP, themes)
    broken = ROADMAP[:row.start()] + row.group(1) + "W42" + row.group(2) + ROADMAP[row.end():]
    with pytest.raises(rm.RoadmapError, match="W42"):
        rm.parse_roadmap(broken)


def test_an_issue_labelled_as_a_close_report_that_is_not_one_stays_unplaced():
    source = rm.read_fixture(FIXTURE)
    report = next(item for item in source["open_issues"] if item["number"] == 826)
    stray = dict(report, number=841, title="Not a close report", html_url=f"https://github.com/{REPO}/issues/841")
    source["open_issues"].append(stray)
    source["close_reports"].append(stray)
    data = build(source)
    assert 841 not in [report["number"] for report in data["autodev"]["close_reports"]]
    unplaced = [issue["number"] for issue in data["unplaced"]]
    assert 841 in unplaced and 826 not in unplaced


def test_an_old_close_report_outside_the_report_window_is_not_unplaced():
    source = rm.read_fixture(FIXTURE)
    report = next(item for item in source["open_issues"] if item["number"] == 826)
    source["close_reports"] = [item for item in source["close_reports"] if item["number"] != 826]
    data = build(source)
    assert report["number"] not in [issue["number"] for issue in data["unplaced"]]


def _page_functions(*names):
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    stages = re.search(r"  const STAGES = \{.*?\n  \};", script, re.S).group(0)
    return "\n".join([stages, *(re.search(rf"  function {name}\(.*?\n  \}}", script, re.S).group(0) for name in names)])


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_github_links_open_in_a_new_tab_and_the_map_links_stay():
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    github = re.search(r'  const GITHUB = "[^"]+";', script).group(0)
    run = github + "\n" + _page_functions("safeHref", "link") + """
const el = (tag) => ({tag});
const look = (element) => ({tag: element.tag, href: element.href, target: element.target, rel: element.rel});
process.stdout.write(JSON.stringify([
  look(link(null, "https://github.com/IEZhu/Agents/issues/620", "#620")),
  look(link(null, "#wave/W0", "W0")),
  look(link(null, "https://example.com/", "elsewhere")),
]));"""
    results = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert results == [
        {"tag": "a", "href": "https://github.com/IEZhu/Agents/issues/620", "target": "_blank",
         "rel": "noopener noreferrer"},
        {"tag": "a", "href": "#wave/W0"},
        {"tag": "span"},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_page_installs_only_a_newer_snapshot_it_can_draw():
    data = build()
    without_selections = copy.deepcopy(data)
    del without_selections["autodev"]["selections"]
    no_count = copy.deepcopy(data)
    del no_count["counts"]["mapped"]["queued"]
    run = _page_functions("stageCounts", "usable", "newer") + f"""
const data = {json.dumps(data)};
const at = (generated_at) => ({{generated_at}});
process.stdout.write(JSON.stringify([
  usable(data), usable({json.dumps(without_selections)}), usable({json.dumps(no_count)}),
  newer(at("2026-12-06T10:00:00Z"), at("2026-12-06T09:00:00Z")),
  newer(at("2026-12-06T08:00:00Z"), at("2026-12-06T09:00:00Z")),
  newer(at("2026-12-06T09:00:00Z"), at("2026-12-06T09:00:00Z")),
  newer(at("not a date"), at("2026-12-06T09:00:00Z")),
  newer(at("2026-12-06T09:00:00Z"), at("not a date")),
  newer(at("not a date"), at("also not a date")),
]));"""
    # Two snapshots make the script too long for one command-line argument: pass it on stdin.
    results = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert results == [True, False, False, True, False, False, False, True, False]

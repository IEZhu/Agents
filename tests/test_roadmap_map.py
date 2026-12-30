"""The roadmap map: docs/roadmap.md is parsed, every stage comes from a documented rule, only
trusted autodev comments count, the page is self-contained, and the Pages workflow stays
read-only outside its deploy job (docs/roadmap-map.md)."""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
import re
import shutil
import subprocess
import urllib.error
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


class FakeTime:
    """What the merge reader uses of the time module: a clock that moves only when it sleeps, or a test says so."""

    def __init__(self):
        self.now, self.pauses = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def fake_time(monkeypatch):
    """No test here really sleeps: the script waits on this clock. Nor does one write a real workflow run's output."""
    timer = FakeTime()
    monkeypatch.setattr(rm, "time", timer, raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    return timer


# --- docs/roadmap.md ------------------------------------------------------------------------------

def test_the_document_gives_ten_waves_with_their_dates_and_counts():
    roadmap = rm.parse_roadmap(ROADMAP)
    waves = {wave["id"]: wave for wave in roadmap["waves"]}
    assert list(waves) == [f"W{index}" for index in range(10)]
    assert (waves["W0"]["start"], waves["W0"]["end"], waves["W0"]["planned"]) == ("2026-12-04", "2026-12-12", 8)
    assert (waves["W9"]["start"], waves["W9"]["end"]) == ("2029-06-18", "2030-02-24")
    assert waves["W0"]["title"] == "Hygiene" and waves["W0"]["level"] == "High"
    assert [lead["number"] for lead in waves["W0"]["lead"]][:2] == [640, 620]
    assert waves["W1"]["carried"] == 52
    assert (roadmap["snapshot"], roadmap["open_at_snapshot"], roadmap["rate_per_week"]) == ("2026-12-04", 263, 2.3)
    assert roadmap["notes"] == []


def test_w0_takes_its_named_issues_and_other_waves_their_themes_minus_w0():
    roadmap = rm.parse_roadmap(ROADMAP)
    waves = {wave["id"]: wave for wave in roadmap["waves"]}
    themes = {theme["name"]: theme for theme in roadmap["themes"]}
    w0 = [640, 620, 539, 790, 796, 666, 180, 410]
    assert roadmap["w0"] == w0 and waves["W0"]["issues"] == w0
    assert waves["W1"]["themes"] == ["Cooperation between sessions", "Day map", "Self-development console",
                                     "Results that hold up"]
    first = set().union(*(set(themes[name]["issues"]) for name in waves["W1"]["themes"]))
    assert set(waves["W1"]["issues"]) == first - set(w0) and len(waves["W1"]["issues"]) == 80
    assert waves["W7"]["themes"] == ["MCP proxy", "Peer delegation (/2)", "Review lenses"]
    assert len(waves["W8"]["themes"]) == 2 and len(waves["W9"]["themes"]) == 3
    assert waves["W6"]["issues"] == [] and waves["W6"]["themes"] == [] and waves["W6"]["planned"] == 99
    every = [number for wave in roadmap["waves"] for number in wave["issues"]]
    assert len(every) == len(set(every)) == sum(theme["planned"] for theme in roadmap["themes"]) == 380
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
    assert any("lists 26 issues" in note for note in roadmap["notes"])


@pytest.mark.parametrize("heading", ["## Waves", "## Themes and coverage", "## What the numbers say"])
def test_a_missing_section_stops_the_build(heading):
    with pytest.raises(rm.RoadmapError):
        rm.parse_roadmap(ROADMAP.replace(heading, "## Renamed"))


# --- stage rules ----------------------------------------------------------------------------------

def pr(number=900, kind="closes", state="open", draft=False, owner_review="", merge_reasons=()):
    return {"number": number, "kind": kind, "state": state, "draft": draft, "owner_review": owner_review,
            "merge_reasons": list(merge_reasons)}


@pytest.mark.parametrize(("issue", "links", "stage", "rule"), [
    ({"state": "closed", "state_reason": "not_planned"}, [pr(state="merged")], "dropped", 1),
    ({"state": "closed", "state_reason": "completed"}, [], "done", 2),
    ({"state": "closed", "state_reason": None}, [pr()], "done", 2),
    ({"state": "open", "labels": ["autodev:blocked"]}, [pr(state="merged")], "in_dev", 3),
    ({"state": "open"}, [pr(state="merged"), pr(901, owner_review="its autodev state says complete")], "in_dev", 3),
    ({"state": "open"}, [pr(owner_review="its autodev state says complete")], "waiting_for_owner", 4),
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
                              "rounds": 2, "max_bot_rounds": None, "review_status": "complete_with_followups",
                              "findings": "high 1", "findings_open": True}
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
             (640, 620, 539, 410, 797, 782, 802, 697, 808, 633, 739, 679, 738, 724, 666, 180, 493, 548, 549, 599)}
    assert stage == {640: ("in_dev", 3), 620: ("next", 8), 539: ("ready", 9), 410: ("in_progress", 6),
                     797: ("in_review", 5), 782: ("waiting_for_owner", 4), 802: ("blocked", 7),
                     697: ("in_progress", 6), 808: ("queued", 10), 633: ("ready", 9), 739: ("done", 2),
                     679: ("in_review", 5), 738: ("in_review", 5), 724: ("in_dev", 3), 666: ("done", 2),
                     180: ("dropped", 1), 493: ("queued", 10), 548: ("blocked", 4),
                     549: ("in_review", 5), 599: ("in_review", 5)}
    assert issues["640"]["prs"][0]["released"] is True and issues["724"]["prs"][0]["released"] is False
    assert issues["808"]["prs"][0]["link"] == "part_of"
    assert [pull["number"] for pull in issues["620"]["prs"]] == [832]  # #794 merged before the lookback window
    assert issues["738"]["prs"][0]["autodev"]["unreadable"] is True
    assert issues["679"]["prs"][0]["autodev"] is None  # the complete state there is not trusted
    assert issues["739"]["close_report"]["number"] == 9826
    assert [risk["number"] for risk in issues["633"]["risks"]] == [825] and issues["640"]["risks"] == []
    assert data["promotion"]["number"] == 830
    assert [issue["number"] for issue in data["unplaced"]] == [819, 825, 9818]
    assert sum(data["counts"]["mapped"].values()) == 380
    assert {wave["id"]: sum(wave["counts"].values()) for wave in data["waves"]}["W6"] == 0
    autodev = data["autodev"]
    assert [report["number"] for report in autodev["close_reports"]] == [9826]
    assert [risk["number"] for risk in autodev["risks"]] == [825]
    assert autodev["step"]["step"] == "state" and autodev["latest"]["number"] == 823
    assert autodev["trusted_comments"] == 8 and autodev["selections"][0]["number"] == 782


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
    # Python 3.14 reads this depth and meets the end of the text instead.
    assert state.keys() == {"unreadable", "error"} and state["unreadable"] is True
    assert state["error"] == "state JSON is nested too deeply" or state["error"].startswith("state JSON: Expecting value")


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
    for answer in source["review_comments"].values():
        for comment in answer:
            comment["user"] = {"login": "login-must-not-leak"}
    data = build(source)
    # The reviews were read, since #835 is ready to merge, but not their authors.
    assert [pull["number"] for pull in data["owner_pulls"]] == [873, 836, 835]
    assert [pull["number"] for pull in data["owner"]["ready"]] == [835]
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
    assert data["schema"] == 3 and data["mode"] == "fixture" and data["generated_at"] == "2026-12-06T12:00:00Z"


def test_a_broken_roadmap_fails_the_build_without_writing(tmp_path, capsys):
    broken = tmp_path / "roadmap.md"
    broken.write_text("# Roadmap\n\nNo status line.\n", encoding="utf-8")
    assert rm.main(["--fixture", str(FIXTURE), "--roadmap", str(broken), "--out", str(tmp_path / "site")]) == 1
    assert "snapshot date" in capsys.readouterr().err and not (tmp_path / "site").exists()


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
    map checks, no answer about one holds everything, and GitHub never works out whether one merges: the
    worst case for the bounds."""
    url = request.full_url
    if url == f"{rm.API}/repos/{REPO}":
        return FakeResponse(PUBLIC)
    if url == f"{rm.API}/graphql":
        return graphql_answer(request, lambda number: merge_answer(number, f"{number:040x}", "UNKNOWN"))
    if "/check-runs?" in url:
        return FakeResponse({"total_count": 101, "check_runs": []})
    found = re.search(r"[?&]page=(\d+)", url)
    page = int(found.group(1)) if found else 1
    following = re.sub(r"([?&])page=\d+", "", url) + f"&page={page + 1}"
    if "/pulls?" in url and "state=open" in url:
        # Seven candidates a page, so the open pull requests read hold more than the map checks.
        items = [open_pull(page * 10 + index, f"{page * 10 + index:040x}") for index in range(7)]
    else:
        items = [{"number": page, "updated_at": "2026-12-06T00:00:00Z", "body": "", "labels": []}]
    return FakeResponse(items, f'<{following}>; rel="next"')


def test_a_live_run_stays_under_its_request_budget_and_reports_truncation():
    github = rm.GitHub("token", opener=endless)
    data = rm.read_live(github, REPO, "2026-12-04", NOW)
    # The repository twice, every list at its bound, three reads for each pull request checked, and the merge
    # states asked for once and again after each pause: 73 requests, which leaves 7 of the budget for redirects;
    # a client refusing the request past its budget is tested below.
    assert data["requests"] == 2 + sum(rm.PAGE_BOUNDS.values()) + 3 * rm.CHECKED_PULLS + 1 + len(rm.MERGE_PAUSES) == 73
    assert data["requests"] <= rm.MAX_REQUESTS == 80
    # The twelve of the fourteen with the highest numbers: all were updated at once.
    checked = [26, 25, 24, 23, 22, 21, 20, 16, 15, 14, 13, 12]
    assert sorted(data["reviews"], key=int, reverse=True) == [str(number) for number in checked]
    assert sorted(data["review_comments"], key=int, reverse=True) == [str(number) for number in checked]
    # Every list was cut, the one-page lists included: no page here holds a promotion to stop at; and
    # so was every answer about a checked pull request.
    assert set(data["truncated"]) == set(rm.PAGE_BOUNDS) | {f"{kind} of #{number}" for number in checked
                                                            for kind in ("check runs", "reviews", "review comments")}


def test_the_comments_and_close_reports_hold_the_measured_volume_and_name_a_cut_past_their_bound():
    # Measured on 2026-12-24: 545 issue comments in the last 14 days, past the five pages of 100 then read, and 32
    # close reports, past the one page of 30. GitHub pages each list by the per_page the read asks for.
    def read(comments, reports):
        def opener(request, timeout):
            url = request.full_url
            if url == f"{rm.API}/repos/{REPO}":
                return FakeResponse(PUBLIC)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            if "/issues/comments?" in url:
                total = comments
            elif query.get("labels") == ["autodev:close-report"]:
                total = reports
            else:
                return FakeResponse([])
            size, page = int(query["per_page"][0]), int(query.get("page", ["1"])[0])
            items = [{"id": index, "number": index, "updated_at": "2026-12-06T00:00:00Z", "body": "", "labels": []}
                     for index in range((page - 1) * size, min(page * size, total))]
            following = f'<{url.split("&page=")[0]}&page={page + 1}>; rel="next"' if page * size < total else ""
            return FakeResponse(items, following)

        source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
        return len(source["comments"]), len(source["close_reports"]), source["truncated"]

    assert read(545, 32) == (545, 32, [])
    # A list that fills its bound exactly holds everything; one item past it is a cut, still named on the map.
    assert read(1000, 100) == (1000, 100, [])
    assert read(1001, 101) == (1000, 100, ["comments", "close_reports"])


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


def test_the_last_release_is_found_although_older_pull_requests_were_updated_since():
    # On 2026-12-26 the 30 pull requests into main updated last held no promotion: a sweep had updated old ones, and
    # #836, the last release, fell off that page, so the map named no release (#1131).
    promotion = {"number": 836, "title": "release: promote dev to main", "merged_at": "2026-12-05T12:39:53Z",
                 "updated_at": "2026-12-05T12:39:53Z", "html_url": f"https://github.com/{REPO}/pull/836",
                 "base": {"ref": "main"}, "head": {"ref": "dev", "repo": {"full_name": REPO}}}
    swept = [{"number": number, "merged_at": "2026-06-09T10:22:12Z", "updated_at": "2026-12-06T10:00:00Z",
              "base": {"ref": "main"}, "head": {"ref": f"feat/{number}", "repo": {"full_name": REPO}}}
             for number in range(1, 31)]
    delivered = closed_pull(720, "2026-12-01T10:00:00Z", "Closes #493")
    asked = []

    def opener(request, timeout):
        url = urllib.parse.urlsplit(request.full_url)
        query = {key: value[0] for key, value in urllib.parse.parse_qs(url.query).items()}
        if request.full_url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if query.get("base") == "main":
            asked.append(query)
            # GitHub's own filter by head and order by creation; either answer names a next page.
            page = [promotion] if query.get("head") == "IEZhu:dev" else swept
            return FakeResponse(page, f'<{rm.API}/next>; rel="next"')
        return FakeResponse([delivered] if query.get("base") == "dev" else [])

    source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    data = rm.build_data(rm.parse_roadmap(ROADMAP), source, REPO, NOW, "live")
    assert (data["promotion"]["number"], data["promotion"]["merged_at"][:10]) == (836, "2026-12-05")
    # An issue delivered before it is marked released.
    assert [(pull["number"], pull["released"]) for pull in data["issues"]["493"]["prs"]] == [(720, True)]
    own = [query for query in asked if "head" in query]
    assert own == [{"state": "closed", "base": "main", "head": "IEZhu:dev", "sort": "created", "direction": "desc",
                    "per_page": "5"}]
    # The page that holds the release is all that is needed of its list, so no cut is named for it.
    assert "promotions" not in source["truncated"]


def test_the_promotions_list_names_its_cut_while_its_page_ends_inside_the_changes_window():
    # The Changes level takes its merges into main from this list. A page that holds a promotion but only pull
    # requests updated in the last seven days may leave one merged in them to the next page, unread: the list is
    # cut there, and the level names the cut instead of showing fewer merges as all of them.
    def truncated(page):
        def opener(request, timeout):
            if request.full_url == f"{rm.API}/repos/{REPO}":
                return FakeResponse(PUBLIC)
            if "base=main" in request.full_url:
                return FakeResponse(page, f'<{rm.API}/next>; rel="next"')
            return FakeResponse([])

        return rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)["truncated"]

    promotion = {"number": 1, "merged_at": "2026-12-05T00:00:00Z", "updated_at": "2026-12-05T00:00:00Z",
                 "head": {"ref": "dev", "repo": {"full_name": REPO}}}
    older = {"number": 2, "merged_at": None, "updated_at": "2026-11-20T00:00:00Z",
             "head": {"ref": "agent/older-change", "repo": {"full_name": REPO}}}
    assert "main_pulls" in truncated([promotion])
    # Once the page also reaches back past the seven days, every merge in them was on it.
    assert "main_pulls" not in truncated([promotion, older])


def test_a_forks_dev_branch_is_not_taken_for_the_promotion():
    fork = {"number": 2, "merged_at": "2026-12-05T00:00:00Z", "head": {"ref": "dev", "repo": {"full_name": "fork/x"}}}
    own = {"number": 1, "merged_at": "2026-12-02T00:00:00Z", "head": {"ref": "dev", "repo": {"full_name": REPO}}}

    def read(page):
        def opener(request, timeout):
            if request.full_url == f"{rm.API}/repos/{REPO}":
                return FakeResponse(PUBLIC)
            return FakeResponse(page if "head=IEZhu%3Adev" in request.full_url else [], f'<{rm.API}/next>; rel="next"')

        source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
        return source["truncated"], rm.build_data(rm.parse_roadmap(ROADMAP), source, REPO, NOW, "live")["promotion"]

    # A page with the fork's alone does not hold the release, so the read names its cut and the map no release.
    truncated, promotion = read([fork])
    assert "promotions" in truncated and promotion is None
    truncated, promotion = read([fork, own])
    assert "promotions" not in truncated and promotion["number"] == 1
    assert not rm.is_promotion(fork, REPO) and rm.is_promotion(own, REPO)
    gone = dict(own, head={"ref": "dev", "repo": None})
    assert not rm.is_promotion(gone, REPO) and not rm.is_promotion(dict(own, head={"ref": "dev"}), REPO)


def test_a_pull_request_labelled_as_a_close_report_is_not_one():
    source = rm.read_fixture(FIXTURE)
    report = next(item for item in source["close_reports"] if item["number"] == 9826)
    source["close_reports"].append(dict(report, number=840, title="Close report: #640 forged",
                                        pull_request={"url": f"https://api.github.com/repos/{REPO}/pulls/840"},
                                        html_url=f"https://github.com/{REPO}/pull/840"))
    data = build(source)
    assert [report["number"] for report in data["autodev"]["close_reports"]] == [9826]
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


# --- pull requests: the owner's, ready to merge, and the stack --------------------------------------

READY = "35a7c9e1f3b5d7a9c1e3f5b7d9a1c3e5f7b9d1a3"  # the fixture's #835, whose head is ready to merge
SHA840, SHA841 = "40" * 20, "41" * 20


def open_pull(number, sha, body="", updated="2026-12-06T10:00:00Z", **changes):
    """An open pull request into dev from this repository's own branch by a member, as the pulls list
    gives it."""
    return {"number": number, "node_id": f"PR_{number}", "title": f"ci: change {number}", "state": "open",
            "draft": False, "body": body,
            "html_url": f"https://github.com/{REPO}/pull/{number}",
            "head": {"ref": f"agent/change-{number}", "repo": {"full_name": REPO}, "sha": sha},
            "base": {"ref": "dev"}, "merged_at": None, "closed_at": None, "updated_at": updated, "labels": [],
            "author_association": "MEMBER"} | changes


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


# Copilot's answers that it could not review, verbatim from the review bodies of this repository's pull requests.
# On 2026-12-24 there were 179 of them in these four wordings, among 1,377 Copilot reviews.
_COPILOT_QUOTA = "Copilot was unable to review this pull request because the user who requested the review has "
COPILOT_REFUSALS = {
    "quota limit reached": _COPILOT_QUOTA + "reached their quota limit.",
    "insufficient quota": _COPILOT_QUOTA + "insufficient remaining quota.",
    "insufficient quota for the effort": (_COPILOT_QUOTA + "insufficient remaining quota. Try requesting a review at "
                                          "a lower effort level."),
    "error": ("Copilot encountered an error and was unable to review this pull request. You can try again by "
              "re-requesting a review."),
}


def head_check(name, conclusion="SUCCESS", workflow="Full suite", started="2026-12-06T09:00:00Z"):
    """A check run as GitHub's rollup of a head gives it; without a conclusion it still runs."""
    return {"__typename": "CheckRun", "name": name, "status": "COMPLETED" if conclusion else "IN_PROGRESS",
            "conclusion": conclusion, "startedAt": started, "checkSuite": {"app": {"slug": "github-actions"},
            "workflowRun": {"event": "pull_request", "workflow": {"name": workflow}}}}


def merge_answer(number, sha, mergeable="MERGEABLE", resolved=0, unresolved=0, checks=None, base="dev"):
    """GitHub's answer to MERGE_QUERY for an open pull request, by default one whose merge nothing stops."""
    threads = [{"isResolved": True}] * resolved + [{"isResolved": False}] * unresolved
    checks = [head_check("documentation")] if checks is None else checks
    return {"number": number, "state": "OPEN", "mergeable": mergeable, "reviewDecision": None, "headRefOid": sha,
            "baseRefName": base,
            "reviewThreads": {"totalCount": len(threads), "nodes": threads},
            "statusCheckRollup": {"contexts": {"totalCount": len(checks), "nodes": checks}} if checks else None}


def graphql_answer(request, answer, errors=()):
    """GitHub's answer to a MERGE_QUERY request: answer(number) for each pull request its ids name, in their order."""
    numbers = [int(identifier.removeprefix("PR_")) for identifier in json.loads(request.data)["variables"]["ids"]]
    body = {"data": {"nodes": [answer(number) for number in numbers]}}
    return FakeResponse(body | {"errors": errors} if errors else body)


def nothing_stops(source, number):
    """source with GitHub's answer that nothing stops the merge of its pull request #number."""
    pull = next(pull for pull in source["open_pulls"] if pull["number"] == number)
    source["merge_states"][str(number)] = merge_answer(number, pull["head"]["sha"], base=pull["base"]["ref"])
    return source


def with_ready_pull(source, number, sha, **changes):
    """source plus a member's open pull request into dev that no issue names and whose head is ready to
    merge: green checks, both review bots on it, no review thread, and no conflict."""
    source["open_pulls"].append(open_pull(number, sha, **changes))
    source["check_runs"][sha] = green_runs(sha)
    source["reviews"][str(number)] = [copilot_review(sha)]
    source["review_comments"][str(number)] = []
    return nothing_stops(source, number)


def listed(source):
    return [pull["number"] for pull in build(source)["owner_pulls"]]


def ready(source):
    return [pull["number"] for pull in build(source)["owner"]["ready"]]


def thread(number, line, reply_to=None, subject="line"):
    """A review comment as pulls/{number}/comments gives it; line is None once a push outdated it."""
    comment = {"id": number, "line": line, "subject_type": subject, "commit_id": SHA840}
    return comment | ({"in_reply_to_id": reply_to} if reply_to else {})


def test_the_owner_pulls_are_the_members_pull_requests_no_mapped_issue_names_with_bots_and_ci():
    data = build()
    pulls = {pull["number"]: pull for pull in data["owner_pulls"]}
    # #873 names only the unplaced #9818, so it is listed; the fixture's other open pull requests are
    # self-development ones, drafts, into another branch, or name an issue in a wave.
    assert list(pulls) == [873, 836, 835]
    assert (pulls[835]["ready"], pulls[835]["head"], pulls[835]["why"]) == (True, READY, (
        "every check passed or was skipped, both review bots finished on head 35a7c9e, every review thread is "
        "resolved, and GitHub finds no conflict"))
    assert (pulls[836]["ready"], pulls[836]["why"]) == (False, "Copilot has not reviewed its head with a body")
    assert (pulls[873]["ready"], pulls[873]["why"]) == (False, "1 thread open")
    assert (pulls[873]["issues"], pulls[873]["base"], pulls[873]["stacked_on"]) == ([9818], "dev", None)
    assert pulls[835]["ci"] == {"read": True, "total": 5, "complete": True, "state": "green", "success": 4,
                                "skipped": 1, "failed": 0, "cancelled": 0, "running": 0, "queued": 0, "other": 0}
    assert pulls[836]["bots"] == {"coderabbit": True, "copilot": False}
    assert pulls[873]["threads"] == {"read": True, "total": 2, "open": 1, "complete": True}
    assert data["source"]["notes"] == []
    # The checked pull requests: the self-development ones first, then the most recently updated.
    candidates, unchecked = rm.checked_pull_candidates(rm.read_fixture(FIXTURE), REPO)
    assert ([pull["number"] for pull in candidates], unchecked) == (
        [872, 870, 871, 873, 836, 835, 828, 827, 823, 822], 0)


def _run(runs, name):
    return next(run for run in runs["check_runs"] if run["name"] == name)


# Each changes the answers about a ready head in one way, and says what the refusal names.
READINESS_FAILURES = {
    "a failed check": (lambda runs, reviews, comments: _run(runs, "tests (ubuntu-latest)").update(
        conclusion="failure"), "concluded failure"),
    "a cancelled check": (lambda runs, reviews, comments: _run(runs, "tests (ubuntu-latest)").update(
        conclusion="cancelled"), "concluded cancelled"),
    "a neutral check": (lambda runs, reviews, comments: _run(runs, "tests (ubuntu-latest)").update(
        conclusion="neutral"), "concluded neutral"),
    "a check in progress": (lambda runs, reviews, comments: _run(runs, "tests (ubuntu-latest)").update(
        status="in_progress", conclusion=None), "is in_progress"),
    "a queued check": (lambda runs, reviews, comments: _run(runs, "tests (ubuntu-latest)").update(
        status="queued", conclusion=None), "is queued"),
    "no check run": (lambda runs, reviews, comments: runs.update(total_count=0, check_runs=[]), "no check ran"),
    "more check runs than the page": (lambda runs, reviews, comments: runs.update(total_count=101),
                                      "more than the page"),
    "no CodeRabbit run": (lambda runs, reviews, comments: runs.update(
        total_count=2, check_runs=[run for run in runs["check_runs"] if run["name"] != "CodeRabbit"]), "CodeRabbit"),
    "CodeRabbit skipped": (lambda runs, reviews, comments: _run(runs, "CodeRabbit").update(conclusion="skipped"),
                           "CodeRabbit"),
    # CodeRabbit's own runs as it concluded them on this repository's heads on 2026-12-22: only a finished
    # review concludes success.
    "CodeRabbit paused": (lambda runs, reviews, comments: _run(runs, "CodeRabbit").update(
        conclusion="skipped", output={"title": "Review paused"}), "CodeRabbit"),
    "CodeRabbit skipped for its base branch": (lambda runs, reviews, comments: _run(runs, "CodeRabbit").update(
        conclusion="skipped", output={"title": "Review skipped: reviews are disabled for this base branch"}),
                                               "CodeRabbit"),
    "CodeRabbit rate limited": (lambda runs, reviews, comments: _run(runs, "CodeRabbit").update(
        conclusion="neutral", output={"title": "Review rate limited"}), "CodeRabbit"),
    "CodeRabbit from another app": (lambda runs, reviews, comments: _run(runs, "CodeRabbit").update(
        app={"slug": "github-actions"}), "CodeRabbit"),
    "Copilot on an older head": (lambda runs, reviews, comments: reviews[0].update(commit_id=SHA841), "Copilot"),
    "Copilot with an empty body": (lambda runs, reviews, comments: reviews[0].update(body=" \n"), "Copilot"),
    "no Copilot review": (lambda runs, reviews, comments: reviews.clear(), "Copilot"),
    "another account's review": (lambda runs, reviews, comments: reviews[0].update(user={"login": "someone"}),
                                 "Copilot"),
    # The last ones change GitHub's answer on the merge.
    "an open thread": (lambda runs, reviews, merge: merge.update(
        reviewThreads={"totalCount": 2, "nodes": [{"isResolved": True}, {"isResolved": False}]}), "1 thread open"),
    "a conflict": (lambda runs, reviews, merge: merge.update(mergeable="CONFLICTING"), "conflicts with dev"),
    "a check started again since its runs were read": (lambda runs, reviews, merge: merge.update(
        statusCheckRollup={"contexts": {"totalCount": 1, "nodes": [head_check("documentation", None)]}}),
                                                       "checks running"),
    "a merge state not known yet": (lambda runs, reviews, merge: merge.update(mergeable="UNKNOWN"),
                                    "merge state not known yet"),
    "a push since the reads": (lambda runs, reviews, merge: merge.update(headRefOid=SHA841), "pushed to while"),
    "a retarget since the reads": (lambda runs, reviews, merge: merge.update(baseRefName="main"), "retargeted while"),
    "a merge since the reads": (lambda runs, reviews, merge: merge.update(state="MERGED"), "closed or merged while"),
}


@pytest.mark.parametrize("case", sorted(READINESS_FAILURES))
def test_a_pull_request_whose_head_is_not_ready_is_not_ready_to_merge(case):
    change, reason = READINESS_FAILURES[case]
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840)
    assert 840 in ready(copy.deepcopy(source))
    runs, reviews, merge = source["check_runs"][SHA840], source["reviews"]["840"], source["merge_states"]["840"]
    change(runs, reviews, merge)
    data = build(source)
    pull = next(pull for pull in data["owner_pulls"] if pull["number"] == 840)
    assert 840 not in [item["number"] for item in data["owner"]["ready"]] and not pull["ready"] and reason in pull["why"]
    is_ready, why = rm.merge_ready(SHA840, runs, reviews, rm.merge_view(merge, SHA840, "dev"))
    assert not is_ready and reason in why


def test_a_head_coderabbit_paused_passes_the_checks_yet_has_no_review():
    # A paused or skipped CodeRabbit run concludes skipped, which the check rule counts as green; only the
    # bot rule, which wants success, keeps such a head from being ready.
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840)
    runs, reviews, comments = source["check_runs"][SHA840], source["reviews"]["840"], source["review_comments"]["840"]
    _run(runs, "CodeRabbit").update(conclusion="skipped", output={"title": "Review paused"})
    assert rm.ci_summary(runs)["state"] == "green"
    assert rm.bot_state(SHA840, runs, reviews) == {"coderabbit": False, "copilot": True}
    assert rm.merge_ready(SHA840, runs, reviews, comments) == (
        False, "CodeRabbit's check run did not succeed on its head")


def test_the_documentation_names_both_places_the_map_is_stricter_than_the_merge_rule():
    # The merge rule accepts a contract-validated second review, and one of an earlier head when the later
    # commits only fix findings or bring in the target; the map sees neither, and its documentation says so.
    doc = " ".join((ROOT / "docs" / "roadmap-map.md").read_text(encoding="utf-8").split())
    assert "so the map shows such a pull request as not ready until Copilot reviews its head." in doc
    assert ("The rule also lets a second review of an earlier head count when every later commit only fixes "
            "review findings or brings in the target branch unchanged, while the map wants Copilot's review of "
            "the current head itself (its `commit_id`), so there too the map is stricter than the rule") in doc
    # What the sentence describes: a Copilot review of the head before does not count for this one.
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840)
    runs, reviews = source["check_runs"][SHA840], [copilot_review(SHA841)]
    assert rm.bot_state(SHA840, runs, reviews) == {"coderabbit": True, "copilot": False}


def test_an_outdated_thread_leaves_a_pull_request_ready_and_unread_threads_do_not():
    # Outdated or on current lines, a thread leaves it ready once it is resolved, and only then. REST says nothing about
    # that, so the map counted the threads on current lines: 2 on #1053 and 3 on #1052 while none was open (#1131).
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840)
    source["review_comments"]["840"] += [thread(1, 12), thread(2, 40), thread(3, None, subject="file"), thread(4, None)]

    def read(answer):
        source["merge_states"]["840"] = answer
        pull = next(pull for pull in build(copy.deepcopy(source))["owner_pulls"] if pull["number"] == 840)
        return pull["ready"], pull["threads"]["total"], pull["threads"]["open"], pull["merge"]["reasons"]

    assert read(merge_answer(840, SHA840, resolved=4)) == (True, 4, 0, [])
    assert read(merge_answer(840, SHA840, resolved=3, unresolved=1)) == (False, 4, 1, ["1 thread open"])
    assert read(merge_answer(840, SHA840, resolved=2, unresolved=2)) == (False, 4, 2, ["2 threads open"])
    # Threads past the page, or that GitHub failed on, are not known to be resolved.
    cut = merge_answer(840, SHA840, resolved=4)
    cut["reviewThreads"]["totalCount"] = 104
    assert read(cut) == (False, 104, 0, ["not every thread was read"])
    for lost in (dict(cut, reviewThreads=None), merge_answer(840, SHA840) | {"unread": ["reviewThreads"]}):
        assert read(lost)[0] is False and read(lost)[3] == ["not every thread was read"]


@pytest.mark.parametrize("refusal", sorted(COPILOT_REFUSALS))
def test_a_copilot_refusal_is_no_review_of_the_head_and_the_reason_names_it(refusal):
    # GitHub records the refusal as a COMMENTED review of the head with a body, like a finished review.
    body = COPILOT_REFUSALS[refusal]
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840)
    source["reviews"]["840"] = [copilot_review(SHA840, body)]
    data = build(copy.deepcopy(source))
    pull = next(pull for pull in data["owner_pulls"] if pull["number"] == 840)
    assert 840 not in [item["number"] for item in data["owner"]["ready"]]
    assert (pull["ready"], pull["bots"]) == (False, {"coderabbit": True, "copilot": False})
    assert pull["why"] == "Copilot answered that it was unable to review its head"
    # A refusal of an earlier head says nothing about this one.
    source["reviews"]["840"] = [copilot_review(SHA841, body)]
    assert rm.merge_ready(SHA840, source["check_runs"][SHA840], source["reviews"]["840"], []) == (
        False, "Copilot has not reviewed its head with a body")


def test_a_copilot_review_of_the_head_counts_beside_a_refusal_and_when_it_quotes_one():
    runs, refusals = green_runs(SHA840), [copilot_review(SHA840, body) for body in COPILOT_REFUSALS.values()]
    review = copilot_review(SHA840)
    # A repeated request refused after the review, or one answered after a refusal, leaves the head reviewed.
    for reviews in ([review], [review, *refusals], [*refusals, review]):
        assert rm.bot_state(SHA840, runs, reviews) == {"coderabbit": True, "copilot": True}
        assert rm.merge_ready(SHA840, runs, reviews, rm.merge_view(merge_answer(840, SHA840), SHA840, "dev"))[0]
    # Only an answer that opens with the refusal is one: a review of a change to these texts may quote them.
    for body in COPILOT_REFUSALS.values():
        quoting = [copilot_review(SHA840, f"## Pull request overview\n\nThe map stops counting this answer:\n\n{body}")]
        assert rm.merge_ready(SHA840, runs, quoting, rm.merge_view(merge_answer(840, SHA840), SHA840, "dev"))[0]


@pytest.mark.parametrize("changes", [
    {"draft": True},
    {"head": {"ref": "agent/x", "repo": {"full_name": "someone/Agents"}, "sha": SHA840}},
    {"head": {"ref": "agent/x", "repo": None, "sha": SHA840}},
    {"base": {"ref": "main"}},
    {"head": {"ref": "agent/x", "repo": {"full_name": REPO}, "sha": "../../issues"}},
    {"author_association": "CONTRIBUTOR"},
], ids=["draft", "fork", "deleted-fork", "into-main", "malformed-head", "not-a-member"])
def test_a_draft_a_fork_or_a_pull_request_not_toward_dev_or_by_another_account_is_not_checked(changes):
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840, **changes)
    candidates, _ = rm.checked_pull_candidates(source, REPO)
    # Not a candidate, so no request is made for it, and its ready answers make it ready to merge for nobody.
    assert 840 not in [pull["number"] for pull in candidates] and 840 not in ready(source)


@pytest.mark.parametrize(("changes", "listed_too"), [
    ({}, True),
    ({"body": "Fixes #9818"}, True),
    ({"draft": True}, True),
    ({"body": "Closes #640"}, False),
    ({"body": "Part of #640"}, False),
    ({"head": {"ref": "claude/issue-539-slice", "repo": {"full_name": REPO}, "sha": SHA840}}, False),
    ({"labels": [{"name": "autodev"}], "head": {"ref": "claude/autodev-539-slice", "repo": {"full_name": REPO},
                                                "sha": SHA840}}, False),
    ({"author_association": "NONE"}, False),
    ({"head": {"ref": "agent/x", "repo": {"full_name": "someone/Agents"}, "sha": SHA840}}, False),
], ids=["no-issue", "names-unplaced", "draft", "closes-mapped", "part-of-mapped", "branch-of-mapped",
        "self-development", "not-a-member", "fork"])
def test_the_owner_pulls_leave_out_what_a_mapped_issue_names_and_what_another_account_opened(changes, listed_too):
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840, **changes)
    data = build(source)
    assert (840 in [pull["number"] for pull in data["owner_pulls"]]) is listed_too
    if changes.get("draft"):
        # A draft is listed but never read: no request is spent on it.
        pull = next(pull for pull in data["owner_pulls"] if pull["number"] == 840)
        assert (pull["checked"], pull["ready"], pull["why"]) == (False, False, "it is a draft")


def test_a_pull_request_a_mapped_issue_names_is_still_checked_and_can_be_ready_to_merge():
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840, body="Closes #640")
    assert 840 in [pull["number"] for pull in rm.checked_pull_candidates(source, REPO)[0]]
    assert 840 in ready(source) and 840 not in listed(source)


def test_at_most_twelve_pull_requests_are_checked_and_the_page_names_the_rest():
    source = rm.read_fixture(FIXTURE)
    for index in range(rm.CHECKED_PULLS + 2):
        with_ready_pull(source, 850 + index, f"{index + 1:040x}", updated=f"2026-12-07T{index:02d}:00:00Z")
    data = build(source)
    # The three self-development ones first, then the nine updated most recently, newest first; the
    # fixture's others and the five oldest added were not read.
    assert [pull["number"] for pull in data["owner"]["ready"]] == [863, 862, 861, 860, 859, 858, 857, 856, 855]
    unread = {pull["number"]: pull["why"] for pull in data["owner_pulls"] if not pull["checked"]}
    assert sorted(unread) == [835, 836, 850, 851, 852, 853, 854, 873]
    assert set(unread.values()) == {"its check runs and reviews were not read"}
    assert data["source"]["notes"] == [
        "The map reads the check runs and reviews of only 12 open pull requests toward dev, the "
        "self-development ones first, then the most recently updated; 12 more were not checked."]
    # What stops a merge comes in one answer for every open pull request, so the unchecked ones say it too.
    assert {pull["number"]: pull["merge"]["reasons"] for pull in data["owner_pulls"] if not pull["checked"]} == {
        835: [], 836: [], 873: ["1 thread open"], 850: [], 851: [], 852: [], 853: [], 854: []}


PULL_FIELDS = {"number", "title", "url", "head", "base", "stacked_on", "draft", "self_development", "stage", "rule",
               "hold", "comment", "autodev", "notice", "issues", "checked", "ci", "bots", "threads", "merge", "ready",
               "why"}


def test_a_listed_pull_request_links_only_to_itself_on_github():
    source = with_ready_pull(rm.read_fixture(FIXTURE), 840, SHA840,
                             html_url=f"https://github.com/{REPO}/issues/640")
    with_ready_pull(source, 841, SHA841, html_url=f"https://example.com/{REPO}/pull/841")
    data = build(source)
    pulls = {pull["number"]: pull for pull in data["owner_pulls"]}
    assert (pulls[840]["url"], pulls[841]["url"]) == (None, None)
    assert all(set(pull) == PULL_FIELDS for pull in data["owner_pulls"] + data["owner"]["ready"])
    assert all(set(pull) == PULL_FIELDS | {"depth"} for pull in data["stack"])


def test_a_live_build_reads_three_answers_for_each_candidate_before_the_last_visibility_check(tmp_path, monkeypatch):
    pulls = [open_pull(840, SHA840), open_pull(841, SHA841, body="Closes #640"),
             open_pull(842, "42" * 20, draft=True)]
    heads = {pull["number"]: pull["head"]["sha"] for pull in pulls}
    calls = []

    def opener(request, timeout):
        url = request.full_url
        calls.append(url)
        if url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if url == f"{rm.API}/graphql":
            return graphql_answer(request, lambda number: merge_answer(number, heads[number]))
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
    # #841 closes a mapped issue, so it is checked but not the owner's to list; #842 is a draft, listed
    # without a read.
    assert [pull["number"] for pull in data["owner_pulls"]] == [842, 840]
    assert [pull["number"] for pull in data["owner"]["ready"]] == [840]
    reads = [f"{rm.API}/repos/{REPO}/{path}?per_page=100" for path in (
        f"commits/{SHA841}/check-runs", "pulls/841/reviews", "pulls/841/comments",
        f"commits/{SHA840}/check-runs", "pulls/840/reviews", "pulls/840/comments")]
    assert [url for url in calls if re.search(r"/(?:check-runs|reviews|comments)\?", url)
            and "/issues/" not in url] == reads
    # Then what stops each merge, in one request for all three, the draft included, and the visibility check.
    assert calls[-8:] == reads + [f"{rm.API}/graphql", f"{rm.API}/repos/{REPO}"]
    assert data["source"]["requests"] == len(calls)
    assert [pull["merge"]["state"] for pull in data["owner_pulls"]] == ["clean", "clean"]


@pytest.mark.parametrize(("change", "why"), [
    (None, None),
    ({"head": {"ref": "agent/change-840", "repo": {"full_name": REPO}, "sha": SHA841}},
     "pushed to while the map read it"),
    ({"base": {"ref": "agent/change-839"}}, "retargeted while the map read it"),
    ({"state": "closed"}, "closed or merged while the map read it"),
], ids=["unchanged", "pushed-to", "retargeted", "closed"])
def test_a_pull_request_that_changes_while_the_map_reads_it_is_not_ready(change, why):
    # The list gives #840 into dev with head SHA840, whose checks and Copilot review pass. What lands after the reviews
    # are read is in GitHub's answer on the merge, which names the head and the base it is about: SHA840's checks next
    # to SHA841's threads, or a retarget, which keeps the head (CodeRabbit on #960).
    pull, calls = open_pull(840, SHA840), []

    def opener(request, timeout):
        url = request.full_url
        calls.append(url)
        if url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if url == f"{rm.API}/graphql":
            now = pull | (change or {})
            answer = merge_answer(840, now["head"]["sha"], base=now["base"]["ref"])
            return graphql_answer(request, lambda number: answer | {"state": now["state"].upper()})
        if "/pulls?" in url and "state=open" in url:
            return FakeResponse([pull])
        if "/check-runs?" in url:
            return FakeResponse(green_runs(SHA840))
        return FakeResponse([copilot_review(SHA840)] if "/reviews?" in url else [])

    source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    data = rm.build_data(rm.parse_roadmap(ROADMAP), source, REPO, NOW, "live")
    # The repository twice, one page of each list, three reads for #840 and one for what stops its merge.
    assert source["requests"] == len(calls) == 2 + len(rm.PAGE_BOUNDS) + 3 + 1
    found = next(item for item in data["owner_pulls"] if item["number"] == 840)
    assert (found["head"], found["base"], found["ready"]) == (SHA840, "dev", change is None)
    assert [item["number"] for item in data["owner"]["ready"]] == ([840] if change is None else [])
    if change:
        assert (found["why"], found["merge"]) == (why, {"state": "unknown", "reasons": [why]})


def _page_constants(*names):
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    return "\n".join(re.search(rf"  const {name} = .*?;\n", script, re.S).group(0) for name in names)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_waiting_for_you_shows_the_ready_pull_requests_after_its_issues_as_github_links():
    page = _page_constants("SVG_NS", "GITHUB", "STAGE_WORDS", "STATUS_ICON", "app") + _page_functions(
        "el", "svgEl", "icon", "disc", "safeHref", "link", "text", "issueOf", "renderSlot", "slots", "asList",
        "mergeReasons", "readyPulls", "counted", "forYouLead")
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
app.data = {json.dumps(build(nothing_stops(rm.read_fixture(FIXTURE), 870)))};
// A chip's words are in its last child; a plain span's are its own.
const words = (node) => (node.childNodes.length ? node.childNodes.at(-1) : node).textContent;
const chips = (numbers, pulls, lead) => {{
  const parent = new FakeNode("div");
  const [key, label, ids, rows, first] = slots(numbers, pulls, lead)[0];
  renderSlot(parent, key, label, ids, rows, first);
  return parent.childNodes[0].childNodes.slice(1).map((node) => ({{ tag: node.tagName, cls: node.className,
    href: node.href, target: node.target, rel: node.rel, status: node.dataset.status, words: words(node) }}));
}};
const github = link(null, "https://github.com/{REPO}/pull/835", null, "wm-jump");
process.stdout.write(JSON.stringify({{
  both: chips(Object.keys(app.data.issues).map(Number), readyPulls(app.data)), pulls: chips([], readyPulls(app.data)),
  neither: chips([], []), board: slots([])[0][3], lead: chips([], [], forYouLead(app.data)),
  leadTitle: forYouLead(app.data).title,
  unsafe: chips([], [{{ number: 840, title: "t", url: "javascript:alert(1)", head: "0", why: "w" }}]),
  github: {{ tag: github.tagName, href: github.href, target: github.target, rel: github.rel }},
}}));"""
    result = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    *issues, pull = result["both"]
    assert [(issue["href"], issue["words"]) for issue in issues] == [("#issue/548", "#548"), ("#issue/782", "#782")]
    # Only the owner's ready pull request: #836 and #873 are the owner's too, but not ready to merge.
    assert (pull["href"], pull["words"]) == (f"https://github.com/{REPO}/pull/835", "PR #835")
    # The element and link attributes of the page's other GitHub links, and the issue chips' class.
    assert {key: pull.get(key) for key in result["github"]} == result["github"]
    assert all((pull["tag"], pull["cls"], pull["status"]) == (issue["tag"], issue["cls"], issue["status"])
               for issue in issues)
    assert result["pulls"] == [pull] and result["board"] == []
    assert result["neither"] == [{"tag": "span", "cls": "wm-list-none", "words": "none"}]
    assert result["unsafe"] == [{"tag": "span", "cls": "wm-jump", "status": "validated", "words": "PR #840"}]
    # The For you count leads the slot and opens the level; with it the slot does not also say none.
    assert result["lead"] == [{"tag": "a", "cls": "wm-jump", "href": "#owner", "status": "needs_attention",
                               "words": "5 for you"}]
    assert result["leadTitle"] == ("2 decisions, 1 pull request ready to merge, 1 close report, 1 new risk issue: "
                                   "open For you")
    # The map's summary is the one that passes them.
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert re.search(r"lists: slots\(allNumbers\.concat\(.*\), readyPulls\(data\), forYouLead\(data\)\)", script)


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


# --- the owner's decisions, the For you level, the stack and the usage gate -------------------------

BLOCKED_COMMENT = f"https://github.com/{REPO}/pull/870#issuecomment-9010"
HEAD = "4f2a9c1d7e5b3a8f6c0d2e4b1a3c5d7e9f0b2a4c"


def test_a_blocked_self_development_pull_request_waits_for_you_with_its_reason_and_comment():
    # The fixture's #870, the bottom of the cloud's stack, was blocked at the bot-round limit.
    data = build(nothing_stops(rm.read_fixture(FIXTURE), 870))
    issue = data["issues"]["548"]
    assert (issue["stage"], issue["rule"]["n"]) == ("waiting_for_owner", 4)
    assert issue["rule"].get("url") == BLOCKED_COMMENT
    # Its state names no bot-round limit, so the reason says that 3 is the default the map assumes.
    assert issue["rule"]["text"] == (
        "pull request #870 is open and its autodev state says review_status blocked at round 3, and 3 is the default "
        "bot-round limit the map assumes: the pipeline holds it for your decision")
    assert [(pull["number"], pull["hold"], pull["owner_review_url"]) for pull in issue["prs"]] == [
        (870, True, BLOCKED_COMMENT)]
    assert data["counts"]["mapped"]["waiting_for_owner"] == 2


@pytest.mark.parametrize(("state", "held"), [
    ({"review_status": "blocked", "rounds": 3, "head": "0123456", "findings_open": True}, True),
    ({"review_status": "blocked", "rounds": 1, "head": HEAD[:7], "findings_open": False}, True),
    ({"review_status": "blocked", "rounds": 1, "head": "0123456", "findings_open": True}, False),
    ({"review_status": "waiting_bots", "rounds": 3, "head": HEAD, "findings_open": True}, True),
    ({"review_status": "changes_requested", "rounds": 4, "head": "0123456", "findings_open": True}, True),
    ({"review_status": "waiting_bots", "rounds": 3, "head": HEAD, "findings_open": False}, False),
    ({"review_status": "complete_with_followups", "rounds": 3, "head": HEAD, "findings_open": True}, False),
    ({"review_status": "waiting_bots", "rounds": 2, "head": HEAD, "findings_open": True}, False),
    ({"review_status": "blocked", "rounds": None, "head": "", "findings_open": True}, False),
    ({"unreadable": True, "error": "state JSON"}, False),
], ids=["blocked-at-the-limit-any-head", "blocked-on-this-head", "blocked-on-an-older-head", "out-of-rounds",
        "past-the-limit", "out-of-rounds-without-findings", "complete-with-followups", "rounds-left",
        "blocked-without-head-or-rounds", "unreadable"])
def test_the_pipeline_holds_a_pull_request_for_you_when_blocked_or_out_of_rounds_with_findings(state, held):
    assert bool(rm.owner_hold({"state": {"unreadable": False} | state}, HEAD)) is held
    assert rm.owner_hold(None, HEAD) == ""


@pytest.mark.parametrize(("findings", "found"), [
    (["review:1"], True), ([], False), ({"high": 1, "low": 0}, True), ({"critical": 0}, False),
    ({"high": True}, False), ("two found", False), (None, False)])
def test_findings_are_open_when_the_state_lists_or_counts_any(findings, found):
    assert rm.findings_open(findings) is found


def with_state(source, number, user=None, comment_id=9900, when="2026-12-06T11:50:00Z", **state):
    """source with a newer trusted state comment on pull request #number, for its current head, written by user:
    by default the account that opened the pull request, as its pipeline writes them."""
    pull = next(pull for pull in source["open_pulls"] if pull["number"] == number)
    fields = {"head": pull["head"]["sha"], "next_attempt": None, "rounds": 1, "review_status": "waiting_bots",
              "findings": []} | state
    source["comments"].insert(0, {
        "id": comment_id, "issue_url": f"https://api.github.com/repos/{REPO}/issues/{number}",
        "html_url": f"https://github.com/{REPO}/pull/{number}#issuecomment-{comment_id}",
        "author_association": "MEMBER", "created_at": when, "updated_at": when, "user": user or pull.get("user"),
        "body": f"<!-- autodev -->\n<!-- autodev:state {json.dumps(fields)} -->\nState of this pull request.\n"})
    return source


def test_a_block_holds_a_stacked_self_development_pull_request_but_no_other_one():
    # #872 is stacked on #871: a completed review would wait for #871, but a block is the owner's decision.
    source = with_state(rm.read_fixture(FIXTURE), 872, review_status="blocked")
    issue = build(nothing_stops(source, 872))["issues"]["599"]
    assert (issue["stage"], issue["rule"]["n"]) == ("waiting_for_owner", 4) and "for the current head" in issue["rule"]["text"]
    # Out of rounds with findings open and the review not complete: the pipeline takes no further round.
    source = with_state(rm.read_fixture(FIXTURE), 872, rounds=3, findings=["review:1"])
    issue = build(nothing_stops(source, 872))["issues"]["599"]
    assert issue["stage"] == "waiting_for_owner" and "at round 3 with findings open" in issue["rule"]["text"]
    # The same state on a pull request that is not a self-development one decides nothing.
    source = with_state(rm.read_fixture(FIXTURE), 822, review_status="blocked", rounds=3, findings=["review:1"])
    assert build(source)["issues"]["797"]["stage"] == "in_review"


# The fixture's pipeline account, which opens the self-development pull requests and writes their state comments,
# and another member's; by numeric id only, as GitHub gives them.
PIPELINE, ANOTHER_MEMBER = {"id": 4000}, {"id": 4001}


def self_development_pull(source):
    """source plus #840, a self-development pull request into dev that the pipeline's account opened, with green
    checks, both review bots on its head and no review thread."""
    return with_ready_pull(source, 840, SHA840, labels=[{"name": "autodev"}], user=PIPELINE,
                           head={"ref": "claude/autodev-539-slice", "repo": {"full_name": REPO}, "sha": SHA840})


def decided_and_ready(source):
    owner = build(source)["owner"]
    return (840 in [item["number"] for item in owner["decisions"] if item["kind"] == "pull"],
            840 in [pull["number"] for pull in owner["ready"]])


def test_a_marked_state_comment_of_another_member_neither_lifts_nor_sets_a_hold():
    # The autodev gate counts only the state comments its run records name, so a newer marked one of another
    # member never changes what it holds, and the map follows the pipeline's own (CodeRabbit on #960).
    def newer(source, user, **state):
        return with_state(source, 840, user=user, comment_id=9901, when="2026-12-06T11:55:00Z", **state)

    held = with_state(self_development_pull(rm.read_fixture(FIXTURE)), 840, review_status="blocked", rounds=3,
                      findings=["review:1"])
    assert decided_and_ready(copy.deepcopy(held)) == (True, False)
    assert decided_and_ready(newer(copy.deepcopy(held), ANOTHER_MEMBER, review_status="complete", rounds=3)) == (
        True, False)
    # The pipeline's own newer state lifts the hold: the review is complete for this head.
    assert decided_and_ready(newer(copy.deepcopy(held), PIPELINE, review_status="complete", rounds=3)) == (False, True)
    # Nor does another member's block hold a pull request whose pipeline completed its review.
    complete = with_state(self_development_pull(rm.read_fixture(FIXTURE)), 840, review_status="complete")
    assert decided_and_ready(newer(copy.deepcopy(complete), ANOTHER_MEMBER, review_status="blocked")) == (False, True)
    assert rm.pipeline_wrote({"user": PIPELINE}, {"user": PIPELINE})
    assert not rm.pipeline_wrote({"user": None}, {"user": None}) and not rm.pipeline_wrote({}, {"user": PIPELINE})


def test_a_self_development_pull_request_is_ready_only_after_a_readable_state_of_its_pipeline():
    # Without one the map cannot tell a hold, which may be older than the comments it reads, from none.
    why = "no readable state comment of its pipeline was read, so a hold cannot be ruled out"
    source = self_development_pull(rm.read_fixture(FIXTURE))
    unreadable = copy.deepcopy(source)
    unreadable["comments"].insert(0, {
        "id": 9902, "issue_url": f"https://api.github.com/repos/{REPO}/issues/840", "user": PIPELINE,
        "html_url": f"https://github.com/{REPO}/pull/840#issuecomment-9902", "author_association": "MEMBER",
        "created_at": "2026-12-06T11:50:00Z", "updated_at": "2026-12-06T11:50:00Z",
        "body": "<!-- autodev -->\n<!-- autodev:state {\"head\": -->\nState of this pull request.\n"})
    for case in (copy.deepcopy(source), with_state(copy.deepcopy(source), 840, user=ANOTHER_MEMBER), unreadable):
        data = build(case)
        pull = next(pull for pull in data["stack"] if pull["number"] == 840)
        assert (pull["ready"], pull["why"]) == (False, why)
        assert 840 not in [item["number"] for item in data["owner"]["ready"]]
    assert decided_and_ready(with_state(copy.deepcopy(source), 840)) == (False, True)


@pytest.mark.parametrize(("limit", "named"), [(2, 2), (5, 5), (None, None), (0, None), (-1, None), (True, None),
                                              ("2", None), (2.5, None)],
                         ids=["two", "five", "absent", "zero", "negative", "bool", "text", "fraction"])
def test_a_state_names_its_own_bot_round_limit_only_as_a_positive_whole_number(limit, named):
    fields = {"head": HEAD, "rounds": 2, "review_status": "waiting_bots"} | (
        {} if limit is None else {"max_bot_rounds": limit})
    state = rm.parse_state(f"<!-- autodev -->\n<!-- autodev:state {json.dumps(fields)} -->\n")
    assert state["max_bot_rounds"] == named and type(state["max_bot_rounds"]) is type(named)
    assert rm.round_limit(state)[0] == (named or rm.BOT_ROUND_LIMIT)


def test_the_bot_round_limit_is_the_one_the_state_names_or_the_default_the_map_assumes():
    # The runner's configuration is private, so the gate's limit can differ from the default (CodeRabbit on #960).
    def at(rounds, **state):
        source = with_state(self_development_pull(rm.read_fixture(FIXTURE)), 840, rounds=rounds, **state)
        owner = build(source)["owner"]
        held = [item["why"] for item in owner["decisions"] if item["kind"] == "pull" and item["number"] == 840]
        return (held[0] if held else None), 840 in [pull["number"] for pull in owner["ready"]]

    open_findings = {"findings": ["review:1"]}
    assert at(3, **open_findings) == (
        "its autodev state is at round 3 with findings open and review_status waiting_bots, and 3 is the default "
        "bot-round limit the map assumes: the pipeline takes no further round, so it waits for your decision", False)
    assert at(2, **open_findings) == (None, True)
    # A lower limit of the pipeline's own holds it sooner, so it is a decision and not ready to merge; a higher one
    # leaves it a round the default would not.
    assert at(2, max_bot_rounds=2, **open_findings) == (
        "its autodev state is at round 2 with findings open and review_status waiting_bots, and 2 is the bot-round "
        "limit its state comment names: the pipeline takes no further round, so it waits for your decision", False)
    assert at(3, max_bot_rounds=5, **open_findings) == (None, True)
    assert at(5, max_bot_rounds=5, **open_findings)[1] is False
    # A block at the limit holds it at any head: an older head here, so only the limit decides.
    blocked = {"review_status": "blocked", "head": "0123456"}
    assert at(2, max_bot_rounds=2, **blocked) == (
        "its autodev state says review_status blocked at round 2, and 2 is the bot-round limit its state comment "
        "names: the pipeline holds it for your decision", False)
    assert at(2, **blocked) == (None, True)
    assert build()["owner"]["bot_round_limit"] == rm.BOT_ROUND_LIMIT == 3


def test_the_for_you_level_lists_decisions_ready_pull_requests_waiting_close_reports_and_new_risks():
    owner = build()["owner"]
    assert [(item["kind"], item["number"]) for item in owner["decisions"]] == [("pull", 870), ("issue", 802)]
    assert (owner["decisions"][0]["comment"], owner["decisions"][0]["issues"]) == (BLOCKED_COMMENT, [548])
    assert owner["decisions"][1]["why"].startswith("labelled autodev:blocked") and owner["decisions"][1]["stage"] == "blocked"
    assert [pull["number"] for pull in owner["ready"]] == [835]
    assert [report["number"] for report in owner["close_reports"]] == [9826]
    assert [risk["number"] for risk in owner["risks"]] == [825]
    assert (owner["count"], owner["risk_days"]) == (5, 7)
    # A closed close report no longer waits, and a risk issue opened more than a week ago is not new.
    source = rm.read_fixture(FIXTURE)
    for item in source["close_reports"]:
        item["state"] = "closed"
    for item in source["risks"]:
        item["created_at"] = "2026-11-28T12:00:00Z"
    owner = build(source)["owner"]
    assert (owner["close_reports"], owner["risks"], owner["count"]) == ([], [], 3)


def test_the_stack_runs_from_dev_upward_with_each_base_stage_ci_threads_and_a_held_update():
    stack = build()["stack"]
    assert [(pull["number"], pull["depth"], pull["base"], pull["stacked_on"]) for pull in stack] == [
        (870, 0, "dev", None), (871, 1, "claude/autodev-548-own-text", 870),
        (872, 2, "claude/autodev-549-replay-liveness", 871)]
    assert [(pull["stage"], pull["ci"]["state"], pull["threads"]["open"]) for pull in stack] == [
        ("blocked", "cancelled", 4), ("in_review", "green", 0), ("in_review", "pending", 1)]
    assert [pull["merge"]["reasons"] for pull in stack] == [
        ["4 threads open", "checks failed: tests (windows-latest)"], [],
        ["conflicts with #871", "1 thread open", "checks running"]]
    assert [pull["issues"] for pull in stack] == [[548], [549], [599]]
    assert [pull["why"] for pull in stack] == ["the pipeline holds it for your decision",
                                               "it is stacked on #870, which merges first",
                                               "it is stacked on #871, which merges first"]
    assert stack[1]["autodev"] == {"review_status": "complete", "rounds": 2, "unreadable": False,
                                   "url": f"https://github.com/{REPO}/pull/871#issuecomment-9011"}
    # #872's newest pipeline comment says the update from #871 was held; an older one said so too.
    assert [pull["notice"] for pull in stack] == [None, None, {
        "kind": "held", "url": f"https://github.com/{REPO}/pull/872#issuecomment-9013", "when": "2026-12-06T10:40:00Z"}]


def test_only_the_newest_pipeline_comment_names_a_held_update_and_each_chain_starts_at_dev():
    source = rm.read_fixture(FIXTURE)
    source["comments"].insert(0, {
        "id": 9950, "issue_url": f"https://api.github.com/repos/{REPO}/issues/872",
        "html_url": f"https://github.com/{REPO}/pull/872#issuecomment-9950", "author_association": "MEMBER",
        "created_at": "2026-12-06T11:40:00Z", "updated_at": "2026-12-06T11:40:00Z",
        "body": "<!-- autodev -->\n**Autodev: the branch below merged cleanly** (cloud run)."})
    # With the autodev label, #823 is a self-development pull request too: a second chain into dev.
    for pull in source["open_pulls"]:
        if pull["number"] == 823:
            pull["labels"] = [{"name": "autodev"}]
    stack = build(source)["stack"]
    assert [(pull["number"], pull["depth"], pull["notice"]) for pull in stack] == [
        (823, 0, None), (870, 0, None), (871, 1, None), (872, 2, None)]


@pytest.mark.parametrize(("body", "notice"), [
    ("**Autodev: stack update held** (cloud run). The new head of #948 does not merge cleanly.", "held"),
    ("**Autodev: stack update held again** (cloud run). Merging it still conflicts in two files.", "held"),
    ("Stack update held. The pull request below moved to a new head.", "held"),
    ('<!-- autodev:state {"head": "abc1234", "rounds": 0} -->\n**Autodev: stack update held** (cloud run).', "held"),
    ("**Autodev: this branch conflicts with its base** (cloud run).", "conflict"),
    ("The branch conflicts with dev after #912 merged. A later run resolves it.", "conflict"),
    ("Round 1 is fixed. The one conflict was tests/test_flows.py, and both sides are kept.", ""),
    ("**Claude autodev (cloud)** · started", ""),
    ("<!-- autodev:selection -->\n| Issue | Score |", ""),
], ids=["held", "held-again", "held-plain", "held-after-state", "conflict-lead", "conflict-sentence",
        "conflict-later-in-the-text", "headline", "selection"])
def test_a_pipeline_comment_names_a_held_stack_update_or_a_conflict_in_its_first_line(body, notice):
    assert rm.comment_notice(("<!-- autodev -->\n" + body).split("\n")) == notice


GATE_NONE = {"seven_day": None, "five_hour": None, "line": None, "limit": None, "reset": None, "stage": "",
             "reported": "", "unknown": False}


@pytest.mark.parametrize(("line", "expected"), [
    ('GATE {"five_hour": null, "seven_day": 0.04} line 0.9 limit 0.9 stage continue reset 2026-12-22T16:00Z '
     "reported open",
     GATE_NONE | {"seven_day": 0.04, "line": 0.9, "limit": 0.9, "reset": "2026-12-22T16:00Z", "stage": "continue",
                  "reported": "open"}),
    ('GATE {"five_hour": 0.09, "seven_day": 0.75} line 0.768 limit 0.818 stage continue reset 2026-12-08T16:00Z '
     "reported closed",
     GATE_NONE | {"seven_day": 0.75, "five_hour": 0.09, "line": 0.768, "limit": 0.818, "reset": "2026-12-08T16:00Z",
                  "stage": "continue", "reported": "closed"}),
    ('GATE unknown: {"seven_day": {"utilization": 0.76, "resetsAt": 1797350400, "status": "allowed_warning"}}',
     GATE_NONE | {"seven_day": 0.76, "reset": "2026-12-15T16:00Z", "unknown": True}),
    ("Gate: five_hour 0.05, seven_day 0.07 (max 0.07).", GATE_NONE | {"seven_day": 0.07, "five_hour": 0.05}),
    ('GATE {"seven_day": true, "five_hour": "high"} line x limit -1 reset soon stage Go!', GATE_NONE),
    ("GATE {not json", GATE_NONE),
], ids=["state-comment", "pace-line-below-the-cap", "unknown-shape", "older-words", "malformed-values", "malformed-json"])
def test_a_gate_line_gives_its_seven_day_use_cap_and_reset(line, expected):
    assert rm.parse_gate(line) == expected


def test_a_gate_line_longer_than_its_display_text_is_parsed_whole():
    # A long five_hour status puts seven_day past the 300 characters kept for display; only that text is cut
    # (CodeRabbit on #960).
    usage = {"five_hour": {"utilization": 0.12, "status": "allowed_warning " * 20},
             "seven_day": {"utilization": 0.76, "resetsAt": 1797350400, "status": "allowed"}}
    line = f"GATE unknown: {json.dumps(usage)}"
    assert line.index('"seven_day"') > 300
    source = rm.read_fixture(FIXTURE)
    source["comments"].insert(0, {
        "id": 9960, "issue_url": f"https://api.github.com/repos/{REPO}/issues/640",
        "html_url": f"https://github.com/{REPO}/issues/640#issuecomment-9960", "author_association": "MEMBER",
        "created_at": "2026-12-06T11:55:00Z", "updated_at": "2026-12-06T11:55:00Z",
        "body": f"<!-- autodev -->\nThe usage gate before this run.\n\n`{line}`\n"})
    gate = build(source)["autodev"]["gate"]
    assert (gate["seven_day"], gate["five_hour"], gate["reset"], gate["unknown"], gate["number"]) == (
        0.76, 0.12, "2026-12-15T16:00Z", True, 640)
    assert len(gate["text"]) == 300 and gate["text"].endswith("…") and line.startswith(gate["text"][:-1])


def test_a_gate_line_set_as_code_is_read_and_the_map_shows_the_newest():
    line = ('GATE {"five_hour": null, "seven_day": 0.61} line 0.85 limit 0.85 stage continue '
            "reset 2026-12-15T16:00Z reported open")
    body = f'<!-- autodev -->\n<!-- autodev:state {{"head": "abc1234", "rounds": 1}} -->\nState.\n\n`{line}`\nkit: x\n'
    assert rm.classify_comment({"id": 4, "body": body}, REPO)["gate"] == line
    newest = ('GATE {"five_hour": 0.12, "seven_day": 0.31} line 0.85 limit 0.85 stage continue '
              "reset 2026-12-08T16:00Z reported open")
    assert build()["autodev"]["gate"] == rm.parse_gate(newest) | {
        "text": newest, "url": f"https://github.com/{REPO}/pull/823#issuecomment-9006", "number": 823,
        "when": "2026-12-06T11:30:00Z"}


def test_the_page_offers_the_for_you_stack_changes_and_rounds_levels_in_its_own_navigation():
    html = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    tabs = re.findall(r'<a href="(#[\w/]+)"[^>]*data-route="(\w+)"', html)
    assert tabs == [("#map", "map"), ("#wave/W0", "wave"), ("#owner", "owner"), ("#stack", "stack"),
                    ("#changes", "changes"), ("#rounds", "rounds"), ("#server", "server")]
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert 'else if (route.view === "owner") renderOwner(view);' in script
    assert 'else if (route.view === "stack") renderStack(view);' in script
    assert 'else if (route.view === "changes") renderChanges(view);' in script
    assert 'else if (route.view === "rounds") renderRounds(view);' in script
    # Every level draws the landing page's cards, which the narrow layout turns into one column.
    for name in ("renderOwner", "renderStack", "renderChanges", "renderRounds"):
        assert 'grid.id = "landing-grid";' in re.search(rf"  function {name}\(.*?\n  \}}", script, re.S).group(0)
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    assert "@media (max-width: 760px) { #landing-grid, .tops { grid-template-columns: minmax(0, 1fr); } }" in css


def test_the_pages_own_rules_take_every_colour_from_the_theme_tokens():
    # The light and the two dark token blocks are the only colours, so a rule of the page's own that names
    # a token follows the Auto, Light and Dark switch.
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    own = css[css.index("   ROADMAP MAP"):]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgb|hsl)a?\(", own)
    for selector in (".rm-stack-pr {", ".rm-meter-used {", '.chip[data-tone="ok"]', ".rm-cards #landing-grid"):
        assert selector in own


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_owner_and_stack_hashes_open_their_levels():
    run = _page_constants("app") + _page_functions("issueOf", "waveOf", "parseRoute") + f"""
app.data = {json.dumps(build())};
const route = (hash) => {{ globalThis.location = {{ hash }}; return parseRoute(); }};
process.stdout.write(JSON.stringify(["#owner", "#stack", "#server", "#owners", "#issue/548"].map(route)));"""
    routes = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert routes == [{"view": "owner"}, {"view": "stack"}, {"view": "server"}, {"view": "map"},
                      {"view": "issue", "wave": "W1", "issue": 548}]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_page_words_each_pull_requests_checks_and_draws_the_stack_top_first():
    data = build()
    # With the autodev label, #823 into dev starts a second chain below the first one's foot.
    source = rm.read_fixture(FIXTURE)
    next(pull for pull in source["open_pulls"] if pull["number"] == 823)["labels"] = [{"name": "autodev"}]
    two_chains = build(source)["stack"]
    run = _page_functions("counted", "asList", "ciWords", "botWords", "percent", "stamp", "gateFacts",
                          "stackSteps") + f"""
const data = {json.dumps(data)};
const pulls = Object.fromEntries(data.owner_pulls.concat(data.stack).map((pull) => [pull.number, pull]));
const steps = (stack) => stackSteps(stack).map((step) => [step.pull.number, step.arrow]);
process.stdout.write(JSON.stringify({{
  ci: [835, 870, 872].map((number) => ciWords(pulls[number].ci)), unread: ciWords({{ read: false }}),
  bots: botWords(pulls[836].bots),
  steps: steps(data.stack), twoChains: steps({json.dumps(two_chains)}), gate: gateFacts(data.autodev.gate),
}}));"""
    words = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert words["ci"] == [["CI 5 of 5 passed or skipped", "ok"], ["CI 3 of 4 passed or skipped, 1 cancelled", "warn"],
                           ["CI 1 of 2 passed or skipped, 1 running or queued", "busy"]]
    assert words["unread"] == ["checks not read", ""]
    assert words["bots"] == ["CodeRabbit on this head", "Copilot not on this head"]
    # Top first: #872 sits on #871, which sits on #870, the one into dev. No arrow joins two chains.
    assert words["steps"] == [[872, True], [871, True], [870, False]]
    assert words["twoChains"] == [[872, True], [871, True], [870, False], [823, False]]
    assert words["gate"] == [["Seven-day use", "31%"], ["Cap", "85%"], ["Line", "85%"],
                             ["Resets", "2026-12-08 16:00 UTC"], ["Five-hour use", "12%"], ["Stage", "continue"],
                             ["Reported", "open"]]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_decisions_card_says_that_3_is_the_default_bot_round_limit_the_map_assumes():
    owner = build()["owner"]
    run = _page_functions("roundLimitNote") + f"""
const notes = [{json.dumps(owner)}, {{ bot_round_limit: 4 }}, {{}}, undefined].map(roundLimitNote);
process.stdout.write(JSON.stringify(notes));"""
    notes = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert notes[0] == ("3 is the default bot-round limit the map assumes, since it cannot read the runner's "
                        "configuration: a limit the pipeline's own state comment names is used instead, and each "
                        "reason says which applies.")
    # The number comes from data.json; one written before the field existed held the same default.
    assert notes[1].startswith("4 is the default bot-round limit") and notes[2] == notes[3] == notes[0]
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    owner_level = re.search(r"  function renderOwner\(.*?\n  \}", script, re.S).group(0)
    assert 'el("p", decide, roundLimitNote(owner), "meta");' in owner_level


# --- what stops the merge of a pull request that rule 4 picks ----------------------------------------

FAILED = [head_check(name, "FAILURE") for name in ("documentation", "check", "tests (ubuntu-latest)", "slow", "model")]
# What GitHub answers about the pull request, and what the map says stops its merge.
STOPPED = {
    "a conflict": ({"mergeable": "CONFLICTING"}, ["conflicts with dev"]),
    "a conflict, on which no check runs": ({"mergeable": "CONFLICTING", "checks": []}, ["conflicts with dev"]),
    "one open thread": ({"resolved": 2, "unresolved": 1}, ["1 thread open"]),
    "open threads": ({"resolved": 3, "unresolved": 5}, ["5 threads open"]),
    "a failed check": ({"checks": [head_check("documentation"), head_check("tests (windows-latest)", "FAILURE")]},
                       ["checks failed: tests (windows-latest)"]),
    "a cancelled check": ({"checks": [head_check("tests (macos-latest)", "CANCELLED")]},
                          ["checks failed: tests (macos-latest)"]),
    "a failed commit status": ({"checks": [{"__typename": "StatusContext", "context": "ci/lint", "state": "ERROR"}]},
                               ["checks failed: ci/lint"]),
    "more failed checks than a card names": (
        {"checks": FAILED}, ["checks failed: documentation, check, tests (ubuntu-latest) and 2 more"]),
    "a running check": ({"checks": [head_check("documentation"), head_check("tests (macos-latest)", None)]},
                        ["checks running"]),
    "a check that waits for a machine": ({"checks": [head_check("slow", None) | {"status": "QUEUED"}]}, ["checks running"]),
    "a pending commit status": ({"checks": [{"__typename": "StatusContext", "context": "ci/lint", "state": "PENDING"}]},
                                ["checks running"]),
    "no check": ({"checks": []}, ["no check ran"]),
    "a state GitHub has not worked out": ({"mergeable": "UNKNOWN"}, ["merge state not known yet"]),
    "a state GitHub left out": ({"mergeable": None}, ["merge state not known yet"]),
    "everything at once": (
        {"mergeable": "CONFLICTING", "unresolved": 2, "checks": [FAILED[0], head_check("slow", None)]},
        ["conflicts with dev", "2 threads open", "checks failed: documentation", "checks running"]),
}


@pytest.mark.parametrize("case", sorted(STOPPED))
def test_a_pull_request_that_rule_4_picks_is_blocked_with_its_reasons_while_something_stops_its_merge(case):
    # The fixture's #823 closes #782, and its pipeline says that its review is complete.
    source, (answer, reasons) = rm.read_fixture(FIXTURE), STOPPED[case]
    head = next(pull["head"]["sha"] for pull in source["open_pulls"] if pull["number"] == 823)
    source["merge_states"]["823"] = merge_answer(823, head, **answer)
    data = build(source)
    issue = data["issues"]["782"]
    assert (issue["stage"], issue["rule"]["n"]) == ("blocked", 4)
    assert issue["rule"]["blocked"] == {"pull": 823, "reasons": reasons}
    assert issue["rule"]["text"] == ("pull request #823 is open and its autodev state for the current head says "
                                     f"review_status complete, but it is not ready to merge: {'; '.join(reasons)}")
    assert issue["rule"]["url"].endswith("/pull/823#issuecomment-9006")
    # It is counted as blocked and not as waiting for the owner, and no list calls it ready.
    before, after = build()["counts"]["mapped"], data["counts"]["mapped"]
    assert {stage: after[stage] - before[stage] for stage in rm.STAGES if after[stage] != before[stage]} == {
        "waiting_for_owner": -1, "blocked": 1}
    assert 823 not in [pull["number"] for pull in data["owner"]["ready"]]


def test_a_pull_request_that_nothing_stops_still_waits_for_the_owner():
    harmless = [head_check("documentation"), head_check("publish", "SKIPPED"), head_check("CodeRabbit", "NEUTRAL")]
    for checks in (None, harmless):
        source = rm.read_fixture(FIXTURE)
        head = next(pull["head"]["sha"] for pull in source["open_pulls"] if pull["number"] == 823)
        source["merge_states"]["823"] = merge_answer(823, head, resolved=7, checks=checks)
        issue = build(source)["issues"]["782"]
        assert (issue["stage"], issue["rule"]["n"]) == ("waiting_for_owner", 4) and "blocked" not in issue["rule"]
        assert issue["rule"]["text"].endswith("says review_status complete")
        assert issue["prs"][0]["merge"]["state"] == "clean" and issue["prs"][0]["merge"]["reasons"] == []


def test_rule_4_never_takes_a_missing_answer_for_a_clean_one_and_prefers_a_pull_request_that_can_merge():
    source = rm.read_fixture(FIXTURE)
    source["merge_states"] = {}
    issue = build(source)["issues"]["782"]
    assert (issue["stage"], issue["rule"]["blocked"]["reasons"]) == ("blocked", ["merge state not known yet"])
    link = pr(owner_review="its review is complete")
    del link["merge_reasons"]
    assert rm.derive_stage({"state": "open"}, [link])[0] == "blocked"
    # Of two that it picks, the one that can merge now decides, whichever GitHub lists first.
    stopped = pr(901, owner_review="its review is complete", merge_reasons=["conflicts with dev"])
    clean = pr(902, owner_review="its review is complete")
    for links in ([stopped, clean], [clean, stopped]):
        stage, rule = rm.derive_stage({"state": "open"}, links)
        assert stage == "waiting_for_owner" and rule["text"].startswith("pull request #902 ")
    # A pull request in review names no reason on its issue: it does not wait for the owner in any case.
    assert rm.derive_stage({"state": "open"}, [pr(merge_reasons=["conflicts with dev"])])[0] == "in_review"


def test_a_hold_that_cannot_merge_is_blocked_on_the_map_and_stays_a_decision_for_the_owner():
    # The fixture's #870 waits for a decision with four threads open and a check cancelled.
    data = build()
    issue = data["issues"]["548"]
    reasons = ["4 threads open", "checks failed: tests (windows-latest)"]
    assert (issue["stage"], issue["rule"]["blocked"]) == ("blocked", {"pull": 870, "reasons": reasons})
    assert "the pipeline holds it for your decision, but it is not ready to merge: " in issue["rule"]["text"]
    decision = data["owner"]["decisions"][0]
    assert (decision["number"], decision["merge"], decision["comment"]) == (870, reasons, BLOCKED_COMMENT)
    assert data["owner"]["count"] == 5


def test_a_run_started_again_on_a_head_replaces_the_checks_of_the_run_before():
    # On 2026-12-26 #1112's head had two runs of Release version: a check of each is in GitHub's rollup.
    def view(*checks):
        return rm.merge_view(merge_answer(840, SHA840, checks=list(checks)), SHA840, "dev")["reasons"]

    early, late = "2026-12-06T09:00:00Z", "2026-12-06T10:00:00Z"
    cancelled, passed = head_check("tests", "CANCELLED", started=early), head_check("tests", started=late)
    assert view(cancelled, passed) == view(passed, cancelled) == []
    failed = ["checks failed: tests"]
    assert view(head_check("tests", started=early), head_check("tests", "FAILURE", started=late)) == failed
    # One that waits for a machine has not started, so it is the newer of the two.
    assert view(head_check("tests", started=late), head_check("tests", None, started=None)) == ["checks running"]
    # The same name in another workflow is another check, whose failure still counts.
    assert view(head_check("tests", "FAILURE", workflow="Shared runtime", started=early), passed) == failed


def merge_reads(*turns, timer=None, seconds=0):
    """What read_merge_states gives for #840 and #841 while GitHub answers each request with the next turn, the
    last one again and again: the mergeable of both, an exception to raise, or errors beside an answer. Each
    request takes seconds on timer's clock. Returns the reasons by number, those still pending, the problem and
    how many requests were made."""
    heads, requests = {840: SHA840, 841: SHA841}, []

    def opener(request, timeout):
        turn = turns[min(len(requests), len(turns) - 1)]
        requests.append(json.loads(request.data)["variables"]["ids"])
        if timer:
            timer.now += seconds
        if isinstance(turn, Exception):
            raise turn
        states, errors = turn if isinstance(turn, tuple) else (turn, ())
        return graphql_answer(request, lambda number: merge_answer(number, heads[number], states[number]), errors)

    answers, pending, problem = rm.read_merge_states(
        rm.GitHub("token", opener=opener), [open_pull(number, sha) for number, sha in heads.items()], timer)
    # Each request asks for both again, so the page shows one moment's answer.
    assert all(ids == ["PR_840", "PR_841"] for ids in requests)
    return ({number: rm.merge_view(answers.get(str(number)), sha, "dev")["reasons"] for number, sha in heads.items()},
            pending, problem, len(requests))


BOTH, ONE, NEITHER = ({840: "MERGEABLE", 841: "CONFLICTING"}, {840: "MERGEABLE", 841: "UNKNOWN"},
                      {840: "UNKNOWN", 841: None})
UNKNOWN = ["merge state not known yet"]


def test_an_unknown_merge_state_is_asked_again_after_growing_pauses_until_github_knows_it(fake_time):
    assert merge_reads(BOTH) == ({840: [], 841: ["conflicts with dev"]}, [], "", 1) and fake_time.pauses == []
    # Neither is known at first, then one, then both: two pauses, the second the longer.
    assert merge_reads(NEITHER, ONE, BOTH) == ({840: [], 841: ["conflicts with dev"]}, [], "", 3)
    assert fake_time.pauses == [4, 8]
    assert list(rm.MERGE_PAUSES) == sorted(set(rm.MERGE_PAUSES)) and sum(rm.MERGE_PAUSES) == 57 <= rm.MERGE_LIMIT == 90


def test_the_asking_ends_at_its_limit_and_what_is_still_unknown_is_never_ready(fake_time):
    assert merge_reads(ONE) == ({840: [], 841: UNKNOWN}, [841], "", 5)
    assert (fake_time.pauses, fake_time.now) == ([4, 8, 15, 30], 57)
    # Slow answers use the limit up too: no pause starts that would end after it.
    slow = FakeTime()
    assert merge_reads(NEITHER, timer=slow, seconds=20) == ({840: UNKNOWN, 841: UNKNOWN}, [840, 841], "", 4)
    assert (slow.pauses, slow.now) == ([4, 8, 15], 107) and slow.now - 20 <= rm.MERGE_LIMIT
    # On the page it is blocked where it would wait for the owner, and no list calls it ready.
    source = with_state(self_development_pull(rm.read_fixture(FIXTURE)), 840, review_status="complete")
    source["open_pulls"][-1]["body"] = "Closes #493"
    assert build(copy.deepcopy(source))["issues"]["493"]["stage"] == "waiting_for_owner"
    source["merge_states"]["840"]["mergeable"], source["merge_pending"] = "UNKNOWN", [840]
    data = build(source)
    assert (data["issues"]["493"]["stage"], data["issues"]["493"]["rule"]["blocked"]["reasons"]) == ("blocked", UNKNOWN)
    assert 840 not in [pull["number"] for pull in data["owner"]["ready"]]
    assert next(pull for pull in data["stack"] if pull["number"] == 840)["why"] == UNKNOWN[0]
    assert data["source"]["notes"] == [
        "GitHub had not worked out whether these pull requests merge when the build stopped asking: #840. None of them "
        "reads as ready, and the next build asks again."]


def test_a_failed_request_is_made_again_and_a_refused_one_is_not(fake_time):
    def http(code, reason):
        return urllib.error.HTTPError(f"{rm.API}/graphql", code, reason, {}, None)

    known = {840: [], 841: ["conflicts with dev"]}
    assert merge_reads(http(502, "Bad Gateway"), TimeoutError("timed out"), BOTH) == (known, [], "", 3)
    assert fake_time.pauses == [4, 8]
    # What an earlier answer gave is kept when a later request fails; the rest stays pending with the problem.
    reasons, pending, problem, requests = merge_reads(ONE, http(502, "Bad Gateway"))
    assert (reasons, pending, requests) == ({840: [], 841: UNKNOWN}, [841], 5) and problem.endswith("502: Bad Gateway")
    # A refusal ends the asking at once, and leaves nothing that a second build soon after would find.
    for refusal in (http(403, "Forbidden"), http(429, "Too Many Requests")):
        fake_time.pauses.clear()
        reasons, pending, problem, requests = merge_reads(refusal, BOTH)
        assert (reasons, pending, requests, fake_time.pauses) == ({840: UNKNOWN, 841: UNKNOWN}, [], 1, [])
        assert str(refusal.code) in problem
    # GraphQL can also refuse in an answer without data.
    github = rm.GitHub("token", opener=lambda request, timeout: FakeResponse(
        {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}))
    assert rm.read_merge_states(github, [open_pull(840, SHA840)]) == (
        {}, [], f"POST {rm.API}/graphql gave no data: RATE_LIMITED")
    # The page says that GitHub gave no answer, and the rest of the map is still built.
    source = rm.read_fixture(FIXTURE)
    source["merge_states"], source["merge_problem"] = {}, problem
    data = build(source)
    assert data["source"]["notes"] == [f"GitHub did not say of every open pull request what stops its merge: {problem}."]
    assert data["counts"]["mapped"]["waiting_for_owner"] == 0 and data["owner"]["ready"] == []


def test_a_field_that_github_refused_is_not_read_as_none(fake_time):
    # GraphQL answers null for a field that the token may not read, and says so beside the data.
    def refused(index, *path):
        return {"type": "FORBIDDEN", "path": ["nodes", index, *path],
                "message": "Resource not accessible by integration"}

    unread = {840: ["not every check was read"], 841: ["conflicts with dev", "not every thread was read"]}
    errors = [refused(0, "statusCheckRollup", "contexts", "nodes", 0), refused(1, "reviewThreads")]
    assert merge_reads((BOTH, errors)) == (unread, [], "", 1)
    assert rm.merge_view(merge_answer(840, SHA840, checks=[]) | {"unread": ["statusCheckRollup"]}, SHA840, "dev") == {
        "state": "unknown", "reasons": ["not every check was read"],
        "threads": {"read": True, "total": 0, "open": 0, "complete": True}}
    assert rm.merge_view(merge_answer(840, SHA840, checks=[None]), SHA840, "dev")["reasons"] == unread[840]
    # Nor do checks past the page of 100.
    cut = merge_answer(840, SHA840)
    cut["statusCheckRollup"]["contexts"]["totalCount"] = 101
    assert rm.merge_view(cut, SHA840, "dev")["reasons"] == unread[840]
    # Without the workflow of a check its re-runs cannot be told apart, so every check counts: one that failed, and a
    # check of the same name that passed later, perhaps in another workflow.
    twice = [head_check("tests", conclusion="FAILURE", started="2026-12-26T08:00:00Z"),
             head_check("tests", started="2026-12-26T09:00:00Z")]
    rerun = merge_answer(840, SHA840, checks=twice)
    assert rm.merge_view(rerun, SHA840, "dev")["reasons"] == []
    path = ("statusCheckRollup", "contexts", "nodes", 0, "checkSuite", "workflowRun")
    answers, *_ = rm.read_merge_states(rm.GitHub("token", opener=lambda request, timeout: graphql_answer(
        request, lambda number: rerun, [refused(0, *path)])), [open_pull(840, SHA840)])
    assert rm.merge_view(answers["840"], SHA840, "dev")["reasons"] == ["checks failed: tests"]
    # One pull request that GitHub refuses whole is an answer too: the build neither waits nor builds twice for it.
    fake_time.pauses.clear()
    gone = rm.GitHub("token", opener=lambda request, timeout: graphql_answer(
        request, lambda number: None, [{"type": "NOT_FOUND", "path": ["nodes", 0]}]))
    answers, pending, _ = rm.read_merge_states(gone, [open_pull(840, SHA840)])
    assert (pending, gone.requests, fake_time.pauses) == ([], 1, [])
    assert rm.merge_view(answers["840"], SHA840, "dev")["reasons"] == ["GitHub gave no answer for it"]
    # Asking again gets the same refusal of the merge itself, so the map does not wait for it.
    assert merge_reads((NEITHER, [refused(0, "mergeable"), refused(1, "mergeable")])) == (
        {840: UNKNOWN, 841: UNKNOWN}, [], "", 1) and fake_time.pauses == []


def test_a_note_names_what_github_left_out_of_its_answers():
    source = rm.read_fixture(FIXTURE)
    source["merge_states"]["835"]["unread"] = ["workflowRun"]
    source["merge_states"]["873"] = {"number": 873, "refused": True}
    assert build(source)["source"]["notes"][-1:] == [
        "GitHub left out a part of its answer for 2 open pull requests: the pull request itself, workflowRun."]


def test_an_answer_without_a_pull_request_takes_back_what_an_earlier_one_said_of_it(fake_time):
    """CodeRabbit on #1191: GitHub drops the whole pull request when a field of it that may not be null fails, and
    names that field. The clean answer of the request before stayed, though the head may have moved since."""
    failed = [{"path": ["nodes", 0, "reviewThreads"], "message": "Something went wrong"}]

    def opener(request, timeout):
        asked.append(request)
        if len(asked) == 1:
            return graphql_answer(request, lambda number: merge_answer(number, heads[number], ONE[number]))
        return graphql_answer(request, lambda number: None if number == 840 else merge_answer(
            number, heads[number], BOTH[number]), failed)

    asked, heads = [], {840: SHA840, 841: SHA841}
    answers, pending, problem = rm.read_merge_states(
        rm.GitHub("token", opener=opener), [open_pull(number, sha) for number, sha in heads.items()])
    assert (sorted(answers), pending, problem, len(asked)) == (["841"], [840], "", 5)
    assert rm.merge_view(answers.get("840"), SHA840, "dev")["state"] == "unknown"


def test_the_query_asks_for_every_field_that_the_tests_answer_with():
    # GitHub sends no field that the query leaves out, so a reason read from one would never appear.
    def names(value):
        if isinstance(value, dict):
            return set(value).union(*map(names, value.values()))
        return set().union(*map(names, value)) if isinstance(value, list) else set()

    asked = set(re.findall(r"\w+", rm.MERGE_QUERY))
    assert names(merge_answer(840, SHA840, unresolved=1)) - asked == set()


def test_a_review_that_asks_for_changes_stops_a_merge_and_a_missing_approval_does_not():
    answer = merge_answer(840, SHA840)
    assert rm.merge_view(answer | {"reviewDecision": "REVIEW_REQUIRED"}, SHA840, "dev")["reasons"] == []
    changes = rm.merge_view(answer | {"reviewDecision": "CHANGES_REQUESTED"}, SHA840, "dev")
    assert (changes["state"], changes["reasons"]) == ("blocked", ["a review asks for changes"])
    # None of its own accord is no decision; one that GitHub failed on may be a review that asks for changes.
    assert rm.merge_view(answer, SHA840, "dev")["state"] == "clean" and answer["reviewDecision"] is None
    lost = rm.merge_view(answer | {"unread": ["reviewDecision"]}, SHA840, "dev")
    assert (lost["state"], lost["reasons"]) == ("unknown", ["the review decision was not read"])


def test_a_draft_does_not_wait_for_the_owner_though_its_pipeline_is_done():
    link = {"number": 7, "kind": "closes", "state": "open", "draft": True, "owner_review": "its review is complete",
            "owner_review_url": None, "stacked_on": None, "merge_reasons": []}
    stage, rule = rm.derive_stage({"number": 1, "state": "open", "labels": []}, [link])
    assert stage == "blocked" and rule["blocked"] == {"pull": 7, "reasons": ["it is a draft"]}
    assert rm.derive_stage({"number": 1, "state": "open", "labels": []}, [link | {"draft": False}])[0] == "waiting_for_owner"


def test_a_check_name_reaches_the_page_without_mentions_or_steering_characters():
    # Anyone who opens a pull request names the checks of its workflows.
    named = merge_answer(840, SHA840, checks=[head_check("te\u202est\u200b @octocat\x07 run", conclusion="FAILURE")])
    assert rm.merge_view(named, SHA840, "dev")["reasons"] == ["checks failed: test run"]


def test_the_map_does_not_wait_for_a_pull_request_that_is_no_longer_open(fake_time):
    # Of a merged or closed pull request GitHub says UNKNOWN for good.
    def opener(request, timeout):
        return graphql_answer(request, lambda number: merge_answer(number, SHA840, "UNKNOWN") | {"state": "MERGED"})

    answers, pending, _ = rm.read_merge_states(rm.GitHub("token", opener=opener), [open_pull(840, SHA840)])
    assert (pending, fake_time.pauses) == ([], []) and rm.merge_known(answers["840"])
    # Without a pull request to ask about there is no request at all.
    assert rm.read_merge_states(rm.GitHub("token", opener=None), []) == ({}, [], "")


def test_the_map_names_the_cut_when_one_query_cannot_ask_about_every_open_pull_request():
    # 101 of them into dev, drafts, so that no other request is spent on one.
    pulls = [open_pull(1000 + index, f"{index + 1:040x}", draft=True) for index in range(rm.MERGE_ASKED + 1)]
    heads, asked = {pull["number"]: pull["head"]["sha"] for pull in pulls}, []

    def opener(request, timeout):
        if request.full_url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if request.full_url == f"{rm.API}/graphql":
            asked.append(len(json.loads(request.data)["variables"]["ids"]))
            return graphql_answer(request, lambda number: merge_answer(number, heads[number]))
        return FakeResponse(pulls if "/pulls?" in request.full_url and "state=open" in request.full_url else [])

    source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    assert (asked, source["truncated"], source["merge_pending"]) == ([100], ["merge states"], [])
    data = rm.build_data(rm.parse_roadmap(ROADMAP), source, REPO, NOW, "live")
    # The one left out, the last on the list, reads as not known.
    states = {pull["number"]: pull["merge"]["reasons"] for pull in data["owner_pulls"]}
    assert len(states) == 101 and {number for number, reasons in states.items() if reasons} == {1100}
    assert states[1100] == UNKNOWN


# One pull request of each kind that rule 4 picks, each with an issue of W1 that the fixture leaves out.
KINDS = {"clean": {}, "conflicting": {"mergeable": "CONFLICTING"}, "threaded": {"resolved": 1, "unresolved": 2},
         "red": {"checks": [head_check("documentation"), head_check("tests (macos-latest)", "FAILURE")]},
         "running": {"checks": [head_check("tests (macos-latest)", None)]}, "unknown": {"mergeable": "UNKNOWN"}}
KIND_REASONS = {"clean": [], "conflicting": ["conflicts with dev"], "threaded": ["2 threads open"],
                "red": ["checks failed: tests (macos-latest)"], "running": ["checks running"], "unknown": UNKNOWN}


def six_pulls():
    """The live answers for six pull requests whose pipeline says that the review is complete, one per kind, and the
    issue each closes."""
    source = rm.read_fixture(FIXTURE)
    taken = {item["number"] for item in source["open_issues"] + source["closed_issues"]}
    wave = next(wave for wave in rm.parse_roadmap(ROADMAP)["waves"] if wave["id"] == "W1")
    free = [number for number in wave["issues"] if number not in taken][:len(KINDS)]
    issues, pulls, answers, comments = dict(zip(KINDS, free)), [], {}, {"open_pulls": [], "comments": []}
    for index, (kind, number) in enumerate(issues.items()):
        sha = f"{index + 1:040x}"
        pull = open_pull(850 + index, sha, body=f"Closes #{number}", user=PIPELINE, labels=[{"name": "autodev"}],
                         head={"ref": f"claude/autodev-{number}-{kind}", "repo": {"full_name": REPO}, "sha": sha})
        pulls.append(pull)
        comments["open_pulls"].append(pull)
        with_state(comments, pull["number"], comment_id=9900 + index, review_status="complete")
        answers[pull["number"]] = merge_answer(pull["number"], sha, **KINDS[kind])

    def opener(request, timeout):
        url = request.full_url
        if url == f"{rm.API}/repos/{REPO}":
            return FakeResponse(PUBLIC)
        if url == f"{rm.API}/graphql":
            return graphql_answer(request, answers.get)
        if "/check-runs?" in url:
            return FakeResponse(green_runs(url.split("/commits/")[1].split("/")[0]))
        if "/pulls?" in url and "state=open" in url:
            return FakeResponse(pulls)
        return FakeResponse(comments["comments"] if "/issues/comments?" in url else [])

    source = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    return issues, rm.build_data(rm.parse_roadmap(ROADMAP), source, REPO, NOW, "live")


def test_a_live_build_reads_each_kind_and_only_the_clean_pull_request_waits_for_the_owner(fake_time):
    issues, data = six_pulls()
    found = {kind: data["issues"][str(number)] for kind, number in issues.items()}
    assert {kind: issue["stage"] for kind, issue in found.items()} == {
        kind: "waiting_for_owner" if kind == "clean" else "blocked" for kind in KINDS}
    assert {kind: issue["rule"].get("blocked", {}).get("reasons", []) for kind, issue in found.items()} == KIND_REASONS
    counts = data["counts"]["mapped"]
    assert (counts["waiting_for_owner"], counts["blocked"]) == (1, 5)
    # GitHub never worked the unknown one out: the build waited its limit out and names it.
    assert fake_time.pauses == [4, 8, 15, 30] and data["source"]["merge_pending"] == [855]


# Enough of a browser to run the whole page, its load included, on a data.json given to it.
PAGE_DOM = """
class FakeNode {
  constructor(tag) { Object.assign(this, { tagName: tag, nodes: [], dataset: {}, className: "", words: "",
    attributes: {}, classList: { add() {}, toggle() {} } }); }
  get children() { return this.nodes; }
  get textContent() { return this.words + this.nodes.map((node) => node.textContent).join(" "); }
  set textContent(value) { this.nodes = []; this.words = String(value); }
  appendChild(node) { this.nodes.push(node); return node; }
  replaceChildren() { this.nodes = []; this.words = ""; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  removeAttribute(name) { delete this.attributes[name]; }
  querySelector() { return null; }
  addEventListener() {}
  *all() { for (const node of this.nodes) { yield node; yield* node.all(); } }
}
const byId = {};
Object.assign(globalThis, { Node: FakeNode, setInterval: () => 0, location: { hash: "" },
  window: { matchMedia: () => ({ addEventListener() {} }), addEventListener() {} },
  document: { getElementById: (id) => byId[id] || (byId[id] = new FakeNode(id)), querySelector: () => null,
    querySelectorAll: () => [], createElement: (tag) => new FakeNode(tag), addEventListener() {},
    createElementNS: (ns, tag) => new FakeNode(tag), documentElement: new FakeNode("html"),
    createTextNode: (value) => { const node = new FakeNode("#text"); node.words = String(value); return node; } } });
"""


def draw(data, *hashes):
    """The page at each hash, drawn by the whole script: the words of its tiles, slots, cards, panel and view."""
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    run = PAGE_DOM + f"""
const data = {json.dumps(data)}, script = {json.dumps(script)}, drawn = [];
globalThis.fetch = async () => ({{ ok: true, json: async () => data }});
const tidy = (node) => node.textContent.replace(/\\s+/g, " ").trim();
(async () => {{
  for (const hash of {json.dumps(hashes)}) {{
    for (const id of Object.keys(byId)) delete byId[id];
    location.hash = hash;
    (0, eval)(script);
    await new Promise((resolve) => setImmediate(resolve));
    if (byId["workmap-page"].dataset.state !== "ready") throw new Error(byId["rm-error-text"].textContent);
    const view = [...byId["rm-view"].all()];
    drawn.push({{ tiles: byId["wm-tiles"].nodes.map(tidy), progress: tidy(byId["wm-progress-text"]),
      slots: Object.fromEntries(byId["wm-lists"].nodes.map((slot) => [slot.dataset.list,
        {{ chips: slot.nodes.slice(1).map(tidy), span: slot.dataset.span === "" }}])),
      cards: Object.fromEntries(view.filter((node) => node.className === "wm-node").map((node) => [node.href,
        {{ words: tidy(node), title: node.title,
          stops: [...node.all()].filter((part) => part.className === "rm-stop").map(tidy) }}])),
      panel: view.filter((node) => node.className === "wm-detail").map(tidy)[0] || "", view: tidy(byId["rm-view"]) }});
  }}
  // As ASCII, since Python reads the output in the platform's own encoding.
  process.stdout.write(JSON.stringify(drawn).replace(/[^\\x00-\\x7f]/g,
    (letter) => "\\\\u" + letter.charCodeAt(0).toString(16).padStart(4, "0")));
}})();"""
    return _node(run)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own script")
def test_the_card_the_dialog_and_the_summary_say_what_stops_each_merge():
    issues, data = six_pulls()
    board, *panels = draw(data, "#wave/W1", *(f"#issue/{number}" for number in issues.values()))
    for (kind, number), page in zip(issues.items(), panels):
        reasons, card = KIND_REASONS[kind], board["cards"][f"#issue/{number}"]
        assert card["stops"] == reasons and all(reason in card["title"] for reason in reasons)
        assert ("you" in card["words"].split()) is (kind == "clean")
        if reasons:
            assert f"but it is not ready to merge: {reasons[0]}." in page["panel"]
            assert f"Stopped before it can wait for you: {reasons[0]}." in page["panel"]
            assert "waiting for you" not in page["panel"] and "labelled autodev:blocked" not in page["panel"]
        else:
            assert "waiting for you" in page["panel"] and "not ready to merge" not in page["panel"]
    # The summary's Blocked slot names every one of them with its reason, more than the four a slot cuts at, in a row
    # of its own; Waiting for you names the clean one alone.
    slots = draw(data, "#map")[0]["slots"]
    waiting = next(number for kind, number in issues.items() if kind == "clean")
    assert slots["you"]["chips"][1:] == [f"#{waiting}"] and slots["you"]["span"] is False
    assert slots["attn"] == {"span": True, "chips": sorted(
        (f"#{number} {KIND_REASONS[kind][0]}" for kind, number in issues.items() if kind != "clean"),
        key=lambda words: int(words[1:].split()[0]))}
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    assert ".wm-list[data-span] { flex-wrap: wrap; overflow: visible; }" in css[css.index("   ROADMAP MAP"):]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own script")
def test_an_issue_blocked_by_its_label_follows_the_ones_whose_merge_is_stopped():
    # #539 gets the label, so that a lower number than #548's would come first by number alone.
    source = rm.read_fixture(FIXTURE)
    next(item for item in source["open_issues"] if item["number"] == 539)["labels"] = [{"name": "autodev:blocked"}]
    page, owner, stack = draw(build(source), "#map", "#owner", "#stack")
    reasons = "4 threads open; checks failed: tests (windows-latest)"
    assert page["slots"]["attn"] == {"span": True, "chips": [f"#548 {reasons}", "#539", "#802"]}
    # With nothing to say about a merge the slot keeps its place in the row, as before.
    assert draw(build(nothing_stops(rm.read_fixture(FIXTURE), 870)), "#map")[0]["slots"]["attn"] == {
        "span": False, "chips": ["#802"]}
    # The other levels say it of each open pull request, also of one whose issue is in review.
    assert "blocked for you 4 threads open checks failed: tests (windows-latest)" in owner["view"]
    assert "conflicts with #871 1 thread open checks running" in stack["view"]
    assert "no conflict, open thread or failed check" in stack["view"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own script")
def test_the_tiles_count_the_unplaced_issues_that_the_lists_name():
    # The tiles counted the issues of the waves alone while the lists below them named the unplaced ones too: 1 in
    # review against 12, 4 in dev against 21 (#1131).
    data = build()
    mapped, unplaced = data["counts"]["mapped"], data["counts"]["unplaced"]
    assert (unplaced["in_review"], unplaced["ready"], unplaced["queued"]) == (1, 1, 1)
    page, server = draw(data, "#map", "#server")
    counts = {words: int(count) for count, words in (tile.split(" ", 1) for tile in page["tiles"])}
    assert counts == {"waiting for you": 1, "in work": 2, "in review": 6, "ready or next": 7, "in dev": 2, "done": 2,
                      "blocked": 2, "dropped": 1, "queued": mapped["queued"] + 1}
    # Every issue the page knows is in one tile, and the progress beside them counts the same issues.
    total = len(data["issues"]) + len(data["unplaced"])
    assert sum(counts.values()) == total == sum(mapped.values()) + sum(unplaced.values())
    assert page["progress"] == f"2 of {total} done · 2 in dev" and server["tiles"] == page["tiles"]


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
    assert set(jobs) == {"build", "deploy", "build-again", "deploy-again"}
    assert jobs["build-again"]["permissions"] == jobs["build"]["permissions"]
    assert jobs["deploy"]["environment"]["name"] == "github-pages" and jobs["deploy"]["needs"] == "build"
    assert jobs["deploy"]["if"] == "github.ref == 'refs/heads/main'"
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert all(job.get("timeout-minutes") for job in jobs.values())
    triggers = workflow["on"]
    assert triggers["schedule"] == [{"cron": "7,27,47 * * * *"}] and "workflow_dispatch" in triggers
    assert triggers["push"]["branches"] == ["main"] and "docs/roadmap.md" in triggers["push"]["paths"]


def test_the_workflow_names_the_request_budget_the_builder_enforces():
    # The build step's name said 40 after the budget had grown to 64 (Copilot on #960).
    step = next(step for step in load_workflow()["jobs"]["build"]["steps"] if "roadmap_map.py" in step.get("run", ""))
    assert f"at most {rm.MAX_REQUESTS} requests" in step["name"] and rm.MAX_REQUESTS == 80
    text = _words((ROOT / "docs" / "roadmap-map.md").read_text(encoding="utf-8"))
    assert f"a budget of {rm.MAX_REQUESTS} requests" in text
    # The count at every bound, and its share for the repository and the lists, as the bounds give them.
    lists = 2 + sum(rm.PAGE_BOUNDS.values())
    asks = 1 + len(rm.MERGE_PAUSES)
    count = lists + 3 * rm.CHECKED_PULLS + asks
    assert f"at every bound it makes {count}: {lists} for the repository and the lists" in text
    assert f"The other {rm.MAX_REQUESTS - count} stay spare for redirects" in text
    # The timer's own figures: the pauses, the most requests they make, and the limit.
    pauses = ", ".join(map(str, rm.MERGE_PAUSES[:-1])) + f" and {rm.MERGE_PAUSES[-1]}"
    assert f"asks again after {pauses} seconds" in text and f"at most {asks} requests" in text
    assert f"no pause that would end more than {rm.MERGE_LIMIT} seconds after the first request" in text


def test_the_site_is_built_from_dev():
    # Built from main, the page showed the plan and the script of the last release for 18 days.
    [checkout] = [step for step in load_workflow()["jobs"]["build"]["steps"] if "actions/checkout@" in step.get("uses", "")]
    assert checkout["with"] == {"ref": "${{ github.ref == 'refs/heads/main' && 'dev' || github.ref }}",
                                "persist-credentials": "false"}


def _words(expression: str) -> str:
    return " ".join(expression.split())


def test_the_map_rebuilds_on_the_events_that_change_it():
    # GitHub ran none of the 20-minute slots for six hours on 2026-12-06, so the schedule is a fallback.
    triggers = load_workflow()["on"]
    # edited: the page shows each issue's current title.
    # deleted: a deleted issue leaves the lists, and a deleted pipeline comment can change the state shown.
    assert triggers["issues"]["types"] == ["opened", "edited", "deleted", "closed", "reopened", "labeled", "unlabeled"]
    assert triggers["issue_comment"]["types"] == ["created", "edited", "deleted"]
    # Full suite: its jobs are the last checks of a pull request to end, so what stops its merge changes with them.
    assert triggers["workflow_run"] == {"workflows": ["Documentation", "Full suite"], "types": ["completed"]}
    # CodeRabbit's check run often finishes last before a pull request waits for the owner. GitHub starts
    # no workflow for a check run that Actions created, so this never fires on the map's own jobs.
    assert triggers["check_run"] == {"types": ["completed"]}
    # The named workflow exists and runs on every pull request and on pushes to dev and main.
    documentation = load_workflow(ROOT / ".github" / "workflows" / "documentation-quality.yml")
    assert documentation["name"] == "Documentation"
    assert documentation["on"]["pull_request"] == "" and {"dev", "main"} <= set(documentation["on"]["push"]["branches"])
    suite = load_workflow(ROOT / ".github" / "workflows" / "full-suite.yml")
    assert suite["name"] == "Full suite" and suite["on"]["pull_request"] == ""


def test_a_run_that_leaves_a_merge_state_unknown_builds_and_publishes_once_more(tmp_path, monkeypatch):
    # GitHub's schedule started 8 of the 144 slots of two days, so a state still unknown when the script stops asking
    # is asked for again by the same run, once, whatever the second build finds.
    jobs = load_workflow()["jobs"]
    build_job, deploy, again, last = (jobs[name] for name in ("build", "deploy", "build-again", "deploy-again"))
    assert build_job["outputs"] == {"merge_pending": "${{ steps.site.outputs.merge_pending }}"}
    [site] = [step for step in build_job["steps"] if step.get("id") == "site"]
    assert "scripts/roadmap_map.py" in site["run"]
    # An empty output, as an older script leaves it, is no number above 0, so nothing is built again.
    assert (again["needs"], again["if"]) == (["build", "deploy"], "needs.build.outputs.merge_pending > 0")
    assert again["steps"] == build_job["steps"] and "outputs" not in again
    assert last == deploy | {"needs": "build-again"}
    # One run cannot hold two artifacts of one name: each build uploads its own, and each deploy job takes the one of
    # the build before it.
    [upload] = [step for step in build_job["steps"] if "upload-pages-artifact@" in step.get("uses", "")]
    [publish] = [step for step in deploy["steps"] if "deploy-pages@" in step.get("uses", "")]
    assert upload["with"]["name"] == "github-pages-${{ github.job }}"
    assert publish["with"]["artifact_name"] == (
        "github-pages-${{ github.job == 'deploy-again' && 'build-again' || 'build' }}")
    # The script tells the workflow how many are pending, and nobody else: without a run's output file it writes none.
    output = tmp_path / "output"
    output.write_text("earlier=1\n", encoding="utf-8")
    pending = rm.read_fixture(FIXTURE) | {"merge_pending": [823, 870]}
    monkeypatch.setattr(rm, "read_fixture", lambda path: copy.deepcopy(pending))
    arguments = ["--fixture", str(FIXTURE), "--out", str(tmp_path / "site")]
    assert rm.main(arguments) == 0 and output.read_text(encoding="utf-8") == "earlier=1\n"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert rm.main(arguments) == 0 and output.read_text(encoding="utf-8") == "earlier=1\nmerge_pending=2\n"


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
    report = next(item for item in source["open_issues"] if item["number"] == 9826)
    stray = dict(report, number=841, title="Not a close report", html_url=f"https://github.com/{REPO}/issues/841")
    source["open_issues"].append(stray)
    source["close_reports"].append(stray)
    data = build(source)
    assert 841 not in [report["number"] for report in data["autodev"]["close_reports"]]
    unplaced = [issue["number"] for issue in data["unplaced"]]
    assert 841 in unplaced and 9826 not in unplaced


def test_an_old_close_report_outside_the_report_window_is_not_unplaced():
    source = rm.read_fixture(FIXTURE)
    report = next(item for item in source["open_issues"] if item["number"] == 9826)
    source["close_reports"] = [item for item in source["close_reports"] if item["number"] != 9826]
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
def test_each_page_draws_only_the_data_schema_it_was_written_for():
    # From schema 2 on owner_pulls lists every pull request of the owner's with its ready flag; schema 1 listed only
    # the ready ones. A page of schema 1 still open would take every listed one as ready, and this page every one
    # of a schema 1 build as not ready, so each refuses the other's data and keeps its last view (CodeRabbit on
    # #960).
    data = build()
    assert data["schema"] == rm.SCHEMA == 3 and {pull["ready"] for pull in data["owner_pulls"]} == {True, False}
    older = copy.deepcopy(data)
    older["schema"] = 1
    older["owner_pulls"] = [{key: pull[key] for key in ("number", "title", "head", "why", "url")}
                            for pull in data["owner_pulls"] if pull["ready"]]
    page = _page_functions("stageCounts", "usable")
    # The page of schema 1 that this one replaces read the same shape under the number 1.
    older_page = page.replace("data.schema === 3", "data.schema === 1")
    assert older_page != page
    run = f"""
const newer = {json.dumps(data)}, older = {json.dumps(older)};
const results = [];
{{ {page}
  results.push(usable(newer), usable(older)); }}
{{ {older_page}
  results.push(usable(newer), usable(older)); }}
process.stdout.write(JSON.stringify(results));"""
    results = json.loads(subprocess.run(["node", "-"], input=run, capture_output=True, text=True, check=True).stdout)
    assert results == [True, False, False, True]
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert 'does not have the shape this page reads (schema 3)' in script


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


# --- the Changes and Review rounds levels ---------------------------------------------------------

def _node(script):
    return json.loads(subprocess.run(["node", "-"], input=script, capture_output=True, text=True, check=True).stdout)


def test_the_changes_feed_holds_each_kind_with_its_time_and_link():
    changes = build()["changes"]
    assert (changes["days"], changes["windows"], changes["since"], changes["until"]) == (
        7, [1, 3, 7], "2026-11-29T12:00:00Z", "2026-12-06T12:00:00Z")
    events = changes["events"]
    found = {(event["kind"], event["number"]): event for event in events}
    page = f"https://github.com/{REPO}"
    # One of each kind with the time it happened and its own page on GitHub.
    expected = {
        ("pull_merged", 831): ("2026-12-06T09:00:00Z", f"{page}/pull/831"),
        ("pull_merged", 830): ("2026-12-05T20:00:00Z", f"{page}/pull/830"),
        ("pull_opened", 873): ("2026-12-06T09:30:00Z", f"{page}/pull/873"),
        ("issue_opened", 819): ("2026-12-06T07:30:00Z", f"{page}/issues/819"),
        ("issue_closed", 180): ("2026-12-05T12:00:00Z", f"{page}/issues/180"),
        ("close_report", 9826): ("2026-12-04T18:00:00Z", f"{page}/issues/9826"),
        ("risk", 825): ("2026-12-05T12:00:00Z", f"{page}/issues/825"),
        ("pipeline", 870): ("2026-12-06T09:45:00Z", f"{page}/pull/870#issuecomment-9010"),
        ("state_report", 823): ("2026-12-06T11:30:00Z", f"{page}/pull/823#issuecomment-9006"),
        ("decision", 870): ("2026-12-06T10:50:00Z", f"{page}/pull/870#issuecomment-9014"),
    }
    assert {key: (found[key]["at"], found[key]["url"]) for key in expected} == expected
    assert {event["kind"] for event in events} == set(rm.CHANGE_KINDS)
    assert all(event["url"].startswith(f"{page}/") and event["at"].endswith("Z") for event in events)
    assert [event["at"] for event in events] == sorted((event["at"] for event in events), reverse=True)
    # What each kind adds to its time and link.
    assert (found[("pull_merged", 830)]["base"], found[("pull_merged", 831)]["base"]) == ("main", "dev")
    assert found[("pull_opened", 872)]["base"] == "claude/autodev-549-replay-liveness"
    assert found[("issue_closed", 180)]["reason"] == "not_planned"
    assert (found[("close_report", 9826)]["issue"], found[("risk", 825)]["issues"]) == (739, [633, 697])
    assert {key: found[("pipeline", key)]["status"] for key in (870, 871, 872)} == {
        870: "blocked", 871: "complete", 872: "waiting_bots"}
    assert (found[("pipeline", 870)]["from"], found[("pipeline", 870)]["rounds"]) == (None, 3)
    # #823 has an autodev branch but not the label, so it is no self-development pull request and its state is
    # only a report.
    assert (found[("state_report", 823)]["status"], found[("state_report", 823)]["pull"]) == ("complete", True)
    assert ("pipeline", 823) not in found
    assert found[("decision", 870)]["text"] == ("Owner's decision on the blocked round: take the first option in the "
                                               "description, a revision per claim, and keep the round limit at three.")
    # A close report and a risk issue are their own kinds; a forged one is an opened issue like any other.
    assert {("issue_opened", 9826), ("issue_opened", 825)}.isdisjoint(found) and ("issue_opened", 9833) in found
    # Only the owner's decision is one: not the owner's other comment, nor a pipeline comment, nor a quoted
    # state; an untrusted state changes no pull request.
    assert [event["number"] for event in events if event["kind"] == "decision"] == [870]
    assert not {("pipeline", 827), ("pipeline", 828), ("state_report", 827), ("state_report", 828)} & set(found)
    assert changes["counts"] == {"pull_merged": 5, "pull_opened": 12, "issue_opened": 4, "issue_closed": 3,
                                 "close_report": 1, "risk": 1, "pipeline": 3, "state_report": 1, "decision": 1}
    assert changes["cut"] is False


def test_the_changes_feed_keeps_the_widest_window_only():
    def kinds(changes):
        return {(event["kind"], event["number"]) for event in changes["events"]}

    now = kinds(build()["changes"])
    # Older than seven days: a merge of August, issues and pull requests opened in November.
    assert {("pull_merged", 794), ("issue_opened", 640), ("pull_opened", 822), ("pull_opened", 794)}.isdisjoint(now)
    roadmap = rm.parse_roadmap(ROADMAP)
    later = kinds(rm.build_data(roadmap, rm.read_fixture(FIXTURE), REPO, NOW + dt.timedelta(days=3), "fixture")["changes"])
    # Three days on, what is older than seven days is gone and the rest stays.
    assert ("pull_opened", 821) in now and ("pull_opened", 821) not in later
    assert ("pull_merged", 792) in now and ("pull_merged", 792) not in later
    assert {("pull_merged", 831), ("decision", 870), ("issue_closed", 180)} <= later


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_page_cuts_one_three_or_seven_days_from_the_feed_and_counts_each_kind():
    changes = build()["changes"]
    run = _page_constants("WINDOWS", "CHANGE_KINDS") + _page_functions("asList", "changesIn", "kindCounts") + f"""
const changes = {json.dumps(changes)};
const cut = (days) => changesIn(changes, days).map((event) => [event.kind, event.number]);
process.stdout.write(JSON.stringify({{ windows: WINDOWS.map(cut), counts: kindCounts(changesIn(changes, 1)),
  undated: changesIn({{ until: "not a date", events: [{{ kind: "risk", at: "also not a date" }}] }}, 7) }}));"""
    result = _node(run)
    one, three, seven = ([tuple(item) for item in found] for found in result["windows"])
    events = [(event["kind"], event["number"]) for event in changes["events"]]
    assert seven == events
    assert one == [(event["kind"], event["number"]) for event in changes["events"]
                   if event["at"] >= "2026-12-05T12:00:00Z"]
    assert three == [(event["kind"], event["number"]) for event in changes["events"]
                     if event["at"] >= "2026-12-03T12:00:00Z"]
    # The edges: a change at the window's first minute is in it; #836 opened a day and four hours before.
    assert ("issue_closed", 180) in one and ("pull_opened", 836) not in one and ("pull_opened", 836) in three
    assert ("pull_opened", 870) in seven and ("pull_opened", 870) not in three
    assert result["counts"] == {"pull_merged": 3, "pull_opened": 5, "issue_opened": 4, "issue_closed": 1,
                                "close_report": 0, "risk": 1, "pipeline": 3, "state_report": 1, "decision": 1}
    # The page knows every kind the generator writes, in its order.
    assert list(result["counts"]) == list(rm.CHANGE_KINDS)
    assert result["undated"] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_window_is_kept_in_the_browser_and_the_page_works_without_storage():
    run = _page_constants("WINDOW_KEY", "WINDOWS") + _page_functions("storedWindow", "storeWindow") + """
const results = [];
const items = new Map();
globalThis.localStorage = { getItem: (key) => items.has(key) ? items.get(key) : null,
  setItem: (key, value) => { items.set(key, String(value)); } };
results.push(storedWindow());
storeWindow(3);
results.push(items.get(WINDOW_KEY), storedWindow());
items.set(WINDOW_KEY, "5");
results.push(storedWindow());
globalThis.localStorage = { getItem() { throw new Error("SecurityError"); },
  setItem() { throw new Error("QuotaExceeded"); } };
storeWindow(1);
results.push(storedWindow());
delete globalThis.localStorage;
storeWindow(1);
results.push(storedWindow());
process.stdout.write(JSON.stringify(results));"""
    # Seven days until a choice is kept; a value the page does not offer, or storage that throws or is
    # missing, leaves seven days and no error.
    assert _node(run) == [7, "3", 3, 7, 7, 7]
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert "app.days = storedWindow();" in script
    switch = re.search(r'button\.addEventListener\("click", \(\) => \{\n\s+app\.days = option;\n\s+storeWindow\(option\);'
                       r'\n\s+render\(false\);', script)
    assert switch, "a window button keeps the choice for this visit, stores it and draws the level again"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_page_words_each_kind_of_change():
    changes = build()["changes"]
    events = {f"{event['kind']} {event['number']}": event for event in changes["events"]}
    turned = {"kind": "pipeline", "status": "complete", "from": "waiting_bots", "rounds": 2}
    reported = {"kind": "state_report", "status": "blocked", "from": "complete", "rounds": 3}
    run = _page_constants("CHANGE_KINDS", "REVIEW_WORDS") + _page_functions("asList", "changeWords", "shortDate", "ymd",
                                                                          "dayWords") + f"""
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const events = {json.dumps(events)};
process.stdout.write(JSON.stringify({{ words: Object.fromEntries(Object.entries(events).map(([key, event]) =>
  [key, changeWords(event)])), turned: changeWords({json.dumps(turned)}), reported: changeWords({json.dumps(reported)}),
  day: dayWords("2026-12-06") }}));"""
    result = _node(run)
    words = result["words"]
    assert words["pull_merged 830"] == ["merged", "ok", "into main"]
    assert words["pull_opened 821"] == ["opened", "busy", "into dev, a draft"]
    assert words["issue_opened 819"] == ["new issue", "", ""]
    assert words["issue_closed 180"] == ["closed", "ok", "as not planned"]
    assert words["close_report 9826"] == ["close report", "", "of #739"]
    assert words["risk 825"] == ["risk issue", "warn", "names #633, #697"]
    assert words["pipeline 870"] == ["pipeline", "warn", "blocked, round 3"]
    assert words["pipeline 872"] == ["pipeline", "busy", "waiting for the bots, round 0"]
    assert words["decision 870"][:2] == ["decision", "warn"] and words["decision 870"][2].startswith("Owner's decision")
    assert result["turned"] == ["pipeline", "ok", "review complete (was waiting for the bots), round 2"]
    # A report the map cannot tie to the pipeline names its status but never takes its tone.
    assert words["state_report 823"] == ["unverified state", "", "review complete, round 2"]
    assert result["reported"] == ["unverified state", "", "blocked (was review complete), round 3"]
    assert result["day"] == "Sun, Dec 6"


def state_comment(comment_id, number, at, author="MEMBER", user=None, **state):
    """A marked state comment on #number, written by user: by default an account the map is not given."""
    fields = {"head": None, "next_attempt": None, "rounds": 1, "review_status": "waiting_bots", "findings": []} | state
    return {"id": comment_id, "issue_url": f"https://api.github.com/repos/{REPO}/issues/{number}",
            "html_url": f"https://github.com/{REPO}/pull/{number}#issuecomment-{comment_id}", "author_association": author,
            "created_at": at, "updated_at": at, "user": user,
            "body": f"<!-- autodev -->\n<!-- autodev:state {json.dumps(fields)} -->\nState of this pull request.\n"}


def test_a_pipeline_change_is_a_state_comment_with_a_new_review_status():
    source = rm.read_fixture(FIXTURE)
    # Before the fixture's blocked state of #870 at 09:45, all by its pipeline: two rounds waiting for the bots,
    # then a state that does not parse, then one by an account that does not belong to the repository.
    source["comments"] += [state_comment(9101, 870, "2026-12-04T12:30:00Z", user=PIPELINE, rounds=1),
                           state_comment(9102, 870, "2026-12-05T12:30:00Z", user=PIPELINE, rounds=2),
                           dict(state_comment(9103, 870, "2026-12-06T08:00:00Z", user=PIPELINE),
                                body="<!-- autodev -->\n<!-- autodev:state {broken -->"),
                           state_comment(9104, 870, "2026-12-06T09:00:00Z", author="NONE", user=PIPELINE,
                                         review_status="complete")]
    turns = [(event["at"], event["status"], event["from"], event["rounds"]) for event in build(source)["changes"]["events"]
             if event["kind"] == "pipeline" and event["number"] == 870]
    assert turns == [("2026-12-06T09:45:00Z", "blocked", "waiting_bots", 3),
                     ("2026-12-04T12:30:00Z", "waiting_bots", None, 1)]
    # A status the pipeline does not report on is no change, but the next one is a turn from it.
    source = rm.read_fixture(FIXTURE)
    source["comments"].append(state_comment(9105, 870, "2026-12-06T09:00:00Z", user=PIPELINE,
                                            review_status="changes_requested"))
    turns = [(event["status"], event["from"]) for event in build(source)["changes"]["events"]
             if event["kind"] == "pipeline" and event["number"] == 870]
    assert turns == [("blocked", "changes_requested")]


def test_only_its_pipelines_state_makes_a_pipeline_change_and_any_other_is_an_unverified_report():
    # Rule 4 reads a self-development pull request's state only from the account that opened it, its pipeline. A
    # marked state of another member there that the feed took for the pipeline's could say complete while the
    # hold stays (CodeRabbit on #962), so it is a report, as is a marked state on any other pull request.
    def turns(source, kind):
        return [(event["number"], event["status"], event["from"]) for event in build(source)["changes"]["events"]
                if event["kind"] == kind]

    def held(source):
        return 870 in [item["number"] for item in build(source)["owner"]["decisions"] if item["kind"] == "pull"]

    source = with_state(rm.read_fixture(FIXTURE), 870, user=ANOTHER_MEMBER, comment_id=9950,
                        when="2026-12-06T11:00:00Z", review_status="complete", rounds=3)
    assert turns(source, "pipeline") == [(872, "waiting_bots", None), (870, "blocked", None), (871, "complete", None)]
    assert turns(source, "state_report") == [(823, "complete", None), (870, "complete", None)]
    assert held(source)
    # The pipeline's own newer state is a pipeline change from its blocked one, and it lifts the hold.
    with_state(source, 870, comment_id=9951, when="2026-12-06T11:10:00Z", review_status="complete", rounds=3)
    assert turns(source, "pipeline")[0] == (870, "complete", "blocked") and not held(source)
    # Nor can a marked state be tied to a pipeline on a pull request the map did not read, or on an issue, though
    # the comment's own link still says which of the two it is on.
    source["comments"] += [state_comment(9952, 999, "2026-12-06T08:00:00Z", user=PIPELINE),
                           dict(state_comment(9953, 640, "2026-12-06T08:10:00Z", user=PIPELINE),
                                html_url=f"https://github.com/{REPO}/issues/640#issuecomment-9953")]
    reports = {event["number"]: event for event in build(source)["changes"]["events"] if event["kind"] == "state_report"}
    assert {number: (reports[number]["status"], reports[number]["pull"]) for number in (999, 640)} == {
        999: ("waiting_bots", True), 640: ("waiting_bots", False)}
    assert {event["number"] for event in build(source)["changes"]["events"] if event["kind"] == "pipeline"} == {
        870, 871, 872}


def test_a_decision_on_a_pull_request_the_feed_does_not_list_is_still_on_a_pull_request():
    # The feed lists the pull requests toward dev and those closed into dev or main, so neither an open promotion
    # into main nor #533 into another branch. A decision there is still on a pull request, as the comment's own
    # link says, and the page names it PR #N, not as if it were on an issue; one on an issue stays on an issue.
    source = rm.read_fixture(FIXTURE)
    source["open_pulls"].append(open_pull(880, "88" * 20, base={"ref": "main"},
                                          head={"ref": "dev", "repo": {"full_name": REPO}, "sha": "88" * 20}))

    def decision(comment_id, number, page):
        return {"id": comment_id, "issue_url": f"https://api.github.com/repos/{REPO}/issues/{number}",
                "html_url": f"https://github.com/{REPO}/{page}/{number}#issuecomment-{comment_id}",
                "author_association": "OWNER", "created_at": "2026-12-06T11:00:00Z",
                "updated_at": "2026-12-06T11:00:00Z", "body": "Approved: promote after this round."}

    source["comments"] += [decision(9970, 880, "pull"), decision(9971, 533, "pull"), decision(9972, 640, "issues")]
    events = build(source)["changes"]["events"]
    assert {event["number"]: event["pull"] for event in events if event["kind"] == "decision"} == {
        880: True, 533: True, 640: False, 870: True}


@pytest.mark.parametrize(("association", "body", "text"), [
    ("MEMBER", "Owner's decision on the blocked round: the first one.",
     "Owner's decision on the blocked round: the first one."),
    ("OWNER", "**Owner decisions of 2026-12-08** (W0 retrospective): D8 accepted.\n\nMore below.",
     "Owner decisions of 2026-12-08 (W0 retrospective): D8 accepted."),
    ("MEMBER", "\nThe owner approved this on 2026-12-08 in the retrospective.",
     "The owner approved this on 2026-12-08 in the retrospective."),
    ("COLLABORATOR", "Decision: merge #924 before #930, @someone-else please rebase.",
     "Decision: merge #924 before #930, please rebase."),
    # A verdict alone opens a decision as the documentation lists it (Copilot on #962).
    ("MEMBER", "Approved: use option A", "Approved: use option A"),
    ("OWNER", "**Rejected**, the second option breaks the stack.", "Rejected, the second option breaks the stack."),
    ("MEMBER", "chose the first option in the description.", "chose the first option in the description."),
    ("MEMBER", "Thanks, this looks right.", None),
    ("MEMBER", "This waits for the owner's decision.", None),
    ("MEMBER", "Approval waits for the bots.", None),
    ("MEMBER", "Chosen by the selection, see above.", None),
    ("MEMBER", "Decided to wait for the bots.", None),
    ("MEMBER", "@coderabbitai review", None),
    ("CONTRIBUTOR", "Owner's decision: none, since I do not own it.", None),
    ("CONTRIBUTOR", "Approved: none, since I do not own it.", None),
    ("MEMBER", "<!-- autodev -->\nOwner's decision implemented.", None),
], ids=["owners-decision", "owner-decisions-in-bold", "owner-approved", "decision-colon-without-the-mention",
        "bare-approved", "bare-rejected-in-bold", "bare-chose", "thanks", "asks-for-a-decision", "approval",
        "chosen", "decided-without-a-colon", "bot-request", "not-a-member", "bare-verdict-not-a-member",
        "pipeline-comment"])
def test_a_members_comment_records_a_decision_by_its_first_line(association, body, text):
    assert rm.decision_text({"author_association": association, "body": body}) == text


def test_every_opening_the_documentation_lists_records_a_decision():
    # docs/roadmap-map.md is the contract of the openings a decision may start with (Copilot on #962).
    doc = (ROOT / "docs" / "roadmap-map.md").read_text(encoding="utf-8")
    changes = rm._section(doc, "Changes")
    item = re.search(r"^- \*\*Decisions\*\*: (.*?)\n(?=\S|\n)", changes, re.S | re.M).group(1)
    openings = re.findall(r'"([^"]+)"', " ".join(item.split()))
    assert {"owner's decision", "the owner decided", "approved", "chose", "decision:", "decided:"} <= {
        opening.lower() for opening in openings}
    missed = [opening for opening in openings
              if rm.decision_text({"author_association": "MEMBER", "body": f"{opening} the first option."}) is None]
    assert missed == []


ROUND_FIELDS = {"number", "title", "url", "base", "stacked_on", "draft", "self_development", "autodev", "read",
                "complete", "why", "limit", "pipeline_rounds", "count", "rounds", "repeat"}


def test_a_review_rounds_row_takes_the_round_limit_its_state_names_as_rule_4_does():
    # Rule 4 and the Review rounds level read the same limit: the max_bot_rounds a self-development pull
    # request's state comment names, else the default the map assumes.
    rows = {row["number"]: row for row in build()["rounds"]}
    assert rows[870]["limit"] == rm.BOT_ROUND_LIMIT
    assert all(row["limit"] is None for row in rows.values() if not row["self_development"])
    source = with_state(rm.read_fixture(FIXTURE), 870, rounds=2, max_bot_rounds=5)
    assert {row["number"]: row for row in build(source)["rounds"]}[870]["limit"] == 5


def test_a_review_rounds_row_names_the_round_count_of_its_pipelines_own_state():
    # The gate compares the rounds its pipeline's state names with the limit, and the rounds read, rebuilt from
    # the bots' public reviews, can differ: #871's pipeline counts two where one was read (CodeRabbit on #962).
    rows = {row["number"]: row for row in build()["rounds"]}
    assert {number: (rows[number]["pipeline_rounds"], rows[number]["count"]) for number in (870, 871, 872, 873)} == {
        870: (3, 3), 871: (2, 1), 872: (0, 0), 873: (None, 1)}
    # A member's state on a pull request that is not a self-development one is no pipeline's count.
    assert (rows[823]["autodev"]["rounds"], rows[823]["pipeline_rounds"]) == (2, None)

    def named(**state):
        source = with_state(rm.read_fixture(FIXTURE), 870, **state)
        return {row["number"]: row for row in build(source)["rounds"]}[870]["pipeline_rounds"]

    # The newest state its pipeline wrote counts, never another member's; a count that is not a whole number of
    # zero or more names none.
    assert (named(rounds=1), named(user=ANOTHER_MEMBER, rounds=1)) == (1, 3)
    assert (named(rounds=-1), named(rounds="2"), named(rounds=2.0)) == (None, None, None)


def test_review_rounds_count_each_head_a_review_bot_reviewed_with_its_findings_by_severity():
    data = build()
    rows = {row["number"]: row for row in data["rounds"]}
    held = rows[870]
    assert (held["count"], held["limit"], held["self_development"], held["read"], held["complete"]) == (
        3, 3, True, True, True)
    # Round 2 holds an architecture note of CodeRabbit's review body, which names no file; round 3 holds
    # Copilot's finding, whose severity its review body gives.
    assert [(item["n"], item["head"][:8], item["bots"], item["findings"], item["total"]) for item in held["rounds"]] == [
        (1, "870d1e2f", ["coderabbit"], {"high": 1, "medium": 0, "low": 0, "unrated": 0}, 1),
        (2, "870e2f3a", ["coderabbit"], {"high": 0, "medium": 2, "low": 1, "unrated": 0}, 3),
        (3, "870a3c5e", ["coderabbit", "copilot"], {"high": 2, "medium": 0, "low": 0, "unrated": 0}, 2)]
    assert held["autodev"] == {"review_status": "blocked", "rounds": 3, "unreadable": False, "url": BLOCKED_COMMENT}
    # A pull request that is not a self-development one has no autodev limit; a clean round still counts.
    assert (rows[873]["limit"], rows[873]["count"]) == (None, 1)
    assert rows[873]["rounds"][0]["findings"] == {"high": 0, "medium": 1, "low": 1, "unrated": 0}
    assert (rows[835]["count"], rows[835]["rounds"][0]["total"], rows[872]["count"], rows[872]["limit"]) == (1, 0, 0, 3)
    # Rounds come from the reviews read: a draft is never read, and a pull request with no answer is not.
    assert (rows[821]["read"], rows[821]["count"], rows[821]["why"]) == (
        False, None, "it is a draft, whose reviews the map does not read")
    assert (rows[822]["read"], rows[822]["why"]) == (False, "its reviews were not read")
    # The flagged first, then the most rounds, then the newest; the unread last.
    assert [row["number"] for row in data["rounds"]] == [870, 836, 873, 871, 835, 872, 828, 827, 823, 822, 821]
    assert all(set(row) == ROUND_FIELDS for row in data["rounds"])
    assert '"login"' not in json.dumps(data["rounds"])


def test_findings_in_one_file_three_rounds_in_a_row_flag_it_and_findings_that_move_do_not():
    rows = {row["number"]: row for row in build()["rounds"]}
    assert rows[870]["repeat"] == {"path": "src/cooperation/service.py", "kind": "file", "rounds": 3, "findings": 5,
                                   "first": 1, "last": 3}
    # #836's findings moved from the page to the guide to the tests, each in another folder.
    assert rows[836]["count"] == 3 and rows[836]["repeat"] is None
    assert [sorted(item["files"]) for item in rows[836]["rounds"]] == [
        ["scripts/roadmap_map.py", "scripts/templates/roadmap-map/map.js"], ["docs/roadmap-map.md"],
        ["tests/test_roadmap_map.py"]]


def _rounds(*files):
    return [{"n": index + 1, "files": {path: 1 for path in paths}} for index, paths in enumerate(files)]


@pytest.mark.parametrize(("files", "expected"), [
    ((["a/x.py"], ["a/x.py"], ["a/x.py"]), ("a/x.py", "file", 1, 3)),
    ((["a/x.py"], ["a/x.py", "b/y.py"], ["a/x.py", "b/y.py"], ["a/x.py", "b/y.py"]), ("a/x.py", "file", 1, 4)),
    ((["c.md"], ["a/x.py"], ["a/y.py"], ["a/b/z.py", "a/z.py"]), ("a/", "directory", 2, 4)),
    ((["a/x.py"], ["b/y.py"], ["c/z.py"]), None),
    ((["a/x.py"], ["a/x.py"], [], ["a/x.py"]), None),
    ((["x.py"], ["y.py"], ["z.py"]), None),
    ((["a/x.py"], ["a/x.py"]), None),
], ids=["one-file", "the-longest-run", "one-folder", "moving", "a-clean-round-breaks-it", "the-root-is-no-folder",
        "two-rounds"])
def test_a_repeated_path_needs_three_rounds_in_a_row(files, expected):
    found = rm.repeated_path(_rounds(*files))
    assert (found if found is None else (found["path"], found["kind"], found["first"], found["last"])) == expected


def test_a_path_repeated_past_the_files_a_round_lists_is_still_flagged():
    # data.json lists the ROUND_FILES files of a round with the most findings, but the repeated path is found on
    # every file: here each round has that many files of its own before the repeated one (Copilot on #962).
    coderabbit = {"id": 136622811, "type": "Bot"}
    reviews, comments = [], []
    for n in (1, 2, 3):
        head, at = str(n) * 40, f"2026-12-0{n}T08:00:00Z"
        reviews.append({"id": n, "user": coderabbit, "commit_id": head, "submitted_at": at, "body": "Review."})
        paths = [f"round{n}/file{index:02}.py" for index in range(rm.ROUND_FILES)] + ["zz/repeated.py"]
        comments += [{"id": 100 * n + index, "user": coderabbit, "pull_request_review_id": n, "path": path,
                      "body": "_Potential issue_ | _Minor_", "created_at": at} for index, path in enumerate(paths)]
    assert (rm.repeated_path(rm.review_rounds(reviews, comments)) or {}).get("path") == "zz/repeated.py"
    source = rm.read_fixture(FIXTURE)
    source["reviews"]["836"], source["review_comments"]["836"] = reviews, comments
    row = {row["number"]: row for row in build(source)["rounds"]}[836]
    assert row["repeat"] == {"path": "zz/repeated.py", "kind": "file", "rounds": 3, "findings": 3, "first": 1,
                             "last": 3}
    # Only the list each round shows is cut; its counts keep every finding.
    assert [(len(item["files"]), "zz/repeated.py" in item["files"], item["total"]) for item in row["rounds"]] == [
        (rm.ROUND_FILES, False, rm.ROUND_FILES + 1)] * 3


def test_a_repeated_path_is_found_on_each_path_as_its_findings_name_it():
    # Root-level files whose names differ only in their spaces, or past the characters data.json shows of a path,
    # are different files: findings that move between them flag nothing (CodeRabbit on #962).
    coderabbit = {"id": 136622811, "type": "Bot"}

    def naming(*rounds):
        reviews, comments = [], []
        for n, paths in enumerate(rounds, 1):
            head, at = str(n) * 40, f"2026-12-0{n}T08:00:00Z"
            reviews.append({"id": n, "user": coderabbit, "commit_id": head, "submitted_at": at, "body": "Review."})
            comments += [{"id": 100 * n + index, "user": coderabbit, "pull_request_review_id": n, "path": path,
                          "body": "_Potential issue_ | _Minor_", "created_at": at} for index, path in enumerate(paths)]
        return reviews, comments

    def row_of(reviews, comments):
        source = rm.read_fixture(FIXTURE)
        source["reviews"]["836"], source["review_comments"]["836"] = reviews, comments
        return {row["number"]: row for row in build(source)["rounds"]}[836]

    spaced = (["a b.py", "a  b.py"], ["a  b.py"], ["a   b.py"])
    assert rm.repeated_path(rm.review_rounds(*naming(*spaced))) is None
    long = "x" * (rm.PATH_SHOWN - 1)
    assert rm.repeated_path(rm.review_rounds(*naming([f"{long}1.py"], [f"{long}2.py"], [f"{long}3.py"]))) is None
    # data.json shows a path shortened, its runs of white space collapsed, adding up the findings of paths shown alike.
    row = row_of(*naming(*spaced))
    assert row["repeat"] is None and [item["files"] for item in row["rounds"]] == [
        {"a b.py": 2}, {"a b.py": 1}, {"a b.py": 1}]
    # A file named in three rounds in a row is still flagged, by its own path, and shown shortened.
    assert (rm.repeated_path(rm.review_rounds(*naming(*[["a  b.py"]] * 3))) or {}).get("path") == "a  b.py"
    assert row_of(*naming(*[[f"{long}1.py"]] * 3))["repeat"] == {
        "path": f"{long}…", "kind": "file", "rounds": 3, "findings": 3, "first": 1, "last": 3}


def test_only_the_review_bots_count_and_a_reply_starts_no_finding():
    coderabbit, copilot = {"id": 136622811, "type": "Bot"}, {"id": 175728472, "type": "Bot"}
    reviews = [{"id": 1, "user": coderabbit, "commit_id": SHA840, "submitted_at": "2026-12-06T08:00:00Z",
                "body": "Review."},
               {"id": 2, "user": {"id": 1, "type": "User"}, "commit_id": SHA841, "submitted_at": "2026-12-06T08:30:00Z",
                "body": "Another account's review is no round."}]
    major = "<!-- coderabbit-ai-generated:v1 -->\n\n**<picture><img alt=\"\"></picture> Major** · **Security**"
    comments = [
        {"id": 10, "user": coderabbit, "pull_request_review_id": 1, "path": "a/x.py", "body": major,
         "created_at": "2026-12-06T08:00:00Z"},
        {"id": 11, "user": coderabbit, "pull_request_review_id": 1, "in_reply_to_id": 10, "path": "b/y.py", "body": major},
        {"id": 12, "user": {"id": 1, "type": "User"}, "pull_request_review_id": 2, "path": "c/z.py", "body": major},
        # A finding whose review was not read counts in the round of the commit it was made on.
        {"id": 13, "user": copilot, "pull_request_review_id": 99, "original_commit_id": SHA841, "path": "b/y.py",
         "body": "Unlisted.", "created_at": "2026-12-06T09:00:00Z"},
    ]
    found = rm.review_rounds(reviews, comments)
    assert [(item["n"], item["head"], item["bots"], item["findings"], item["files"]) for item in found] == [
        (1, SHA840, ["coderabbit"], {"high": 1, "medium": 0, "low": 0, "unrated": 0}, {"a/x.py": 1}),
        (2, SHA841, ["copilot"], {"high": 0, "medium": 0, "low": 0, "unrated": 1}, {"b/y.py": 1})]
    # A review with an empty body, such as one that only replies in a thread, makes no round.
    assert rm.review_rounds([dict(reviews[0], body=" ")], []) == []
    assert rm.review_rounds(None, comments) is None


@pytest.mark.parametrize("refusal", sorted(COPILOT_REFUSALS))
def test_a_head_that_copilot_only_refused_to_review_is_no_round(refusal):
    coderabbit, copilot = {"id": 136622811, "type": "Bot"}, {"id": 175728472, "type": "Bot"}

    def review(number, user, head, body):
        return {"id": number, "user": user, "commit_id": head, "submitted_at": f"2026-12-06T0{number}:00:00Z",
                "body": body}

    def rounds(*reviews, comments=()):
        return [(item["n"], item["head"], item["at"][11:13], item["bots"])
                for item in rm.review_rounds(list(reviews), list(comments))]

    body = COPILOT_REFUSALS[refusal]
    refused = review(1, copilot, SHA840, body)
    assert rounds(refused) == []
    # Another bot's review makes the head a round, from the time of that review and without Copilot.
    assert rounds(refused, review(2, coderabbit, SHA840, "Review.")) == [(1, SHA840, "02", ["coderabbit"])]
    # So does Copilot's own once it answers a later request, and one that quotes the refusal.
    assert rounds(refused, review(3, copilot, SHA840, f"## Overview\n\nNo longer a round:\n\n{body}")) == [
        (1, SHA840, "03", ["copilot"])]
    # The words are Copilot's: another bot's review that opens with them is a review.
    assert rounds(review(4, coderabbit, SHA840, body)) == [(1, SHA840, "04", ["coderabbit"])]


def test_a_refused_head_between_rounds_does_not_hide_a_repeated_path():
    # Findings landed in one file in each of the three rounds. The head after the second, which Copilot refused to
    # review and nobody else did, counted as a round without findings and broke the run.
    coderabbit, copilot = {"id": 136622811, "type": "Bot"}, {"id": 175728472, "type": "Bot"}
    reviews, comments = [], []
    for n in (1, 2, 3, 4):
        head, at = str(n) * 40, f"2026-12-0{n}T08:00:00Z"
        if n == 3:
            reviews.append({"id": n, "user": copilot, "commit_id": head, "submitted_at": at,
                            "body": COPILOT_REFUSALS["insufficient quota"]})
            continue
        reviews.append({"id": n, "user": coderabbit, "commit_id": head, "submitted_at": at, "body": "Review."})
        comments.append({"id": 10 * n, "user": coderabbit, "pull_request_review_id": n, "path": "a/x.py",
                         "body": "_Potential issue_ | _Minor_", "created_at": at})
    source = rm.read_fixture(FIXTURE)
    source["reviews"]["836"], source["review_comments"]["836"] = reviews, comments
    row = {row["number"]: row for row in build(source)["rounds"]}[836]
    assert (row["count"], [item["head"][0] for item in row["rounds"]]) == (3, ["1", "2", "4"])
    assert row["repeat"] == {"path": "a/x.py", "kind": "file", "rounds": 3, "findings": 3, "first": 1, "last": 3}


def test_each_bots_severity_is_read_from_its_own_words():
    assert rm.coderabbit_severity("<!-- coderabbit-ai-generated:v1 -->\n\n**<picture><img alt=\"\"></picture> Major** · "
                                  "**Functional Correctness**\n\n**Fix a minor slip.**") == "major"
    assert rm.coderabbit_severity("_Potential issue_ | _Minor_\n\n**Title**") == "minor"
    assert rm.coderabbit_severity("**A title without a label**\n\nMajor words later.") == ""
    copilot = (f'- <picture><img alt="High severity"></picture> [Title](https://github.com/{REPO}/pull/935'
               f'#discussion_r4879701992) · New\n- <img alt="Low severity"> [Other](https://github.com/{REPO}/pull/935'
               '#discussion_r12)')
    assert rm.copilot_severities(copilot) == {4879701992: "high", 12: "low"}
    body = ("<!-- actionable-findings-layout:v1 -->\n## Actionable comments\n<details>\n"
            '<summary><sub><picture><img alt="Major"></picture></sub> 2</summary>\n<ol>\n'
            "<li><!-- actionable-inline:1 --><a href=\"#\">Posted inline.</a></li>\n"
            "<li><div><strong>Outside the diff.</strong></div>\n<div><code>src/a.py</code>, lines <code>3-4</code>"
            "</div></li>\n"
            "</ol>\n</details>\n<details>\n"
            '<summary><sub><picture><img alt="Nitpick"></picture></sub> 1</summary>\n'
            "<li><div><strong>A nit.</strong></div>\n<div><code>tests/b.py</code>, lines <code>9</code></div></li>\n"
            "<li><!-- actionable-architecture-row:start --><div>A design note of the group.</div>"
            "<!-- actionable-architecture-row:end --></li>\n<li><!-- actionable-inline:2 --><a href=\"#\">Inline.</a>"
            "<!-- actionable-architecture-row:start --><div>Context of an inline finding.</div>"
            "<!-- actionable-architecture-row:end --></li>\n"
            "</details>\n<!-- actionable-architecture-row:start -->\n<sub><img alt=\"Trivial\"></sub> A design note.\n"
            "<!-- actionable-architecture-row:end -->\n#### Architecture Findings\n"
            "<!-- actionable-architecture-row:start -->"
            "\n<!-- severity:major -->\n<div>A note of its own.</div>\n<!-- actionable-architecture-row:end -->\n"
            "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n<div>A note on an inline finding.</div>\n"
            "<!-- actionable-architecture-row:end -->\n\n<em>Also flagged inline.</em>\n"
            "<!-- actionable-architecture-row:start -->\n<sub><img alt=\"Minor\"></sub> Flagged inline too.\n"
            "<!-- actionable-architecture-row:end -->\n\n_Also flagged inline._")
    assert rm.coderabbit_body_findings(body) == [("major", "src/a.py"), ("nitpick", "tests/b.py"), ("nitpick", ""),
                                                 ("trivial", ""), ("major", "")]
    assert [rm.severity_band(word) for word in ("Critical", "major", "HIGH", "minor", "medium", "trivial", "nitpick",
                                                "low", "", None, "odd")] == [
        "high", "high", "high", "medium", "medium", "low", "low", "low", "unrated", "unrated", "unrated"]


def test_the_review_bots_are_the_accounts_the_autodev_gate_allowlists():
    from src.schedules import gate
    assert set(rm.REVIEW_BOTS) == set(gate.TRUSTED_BOTS.values())
    # The fixture names a review bot by its id, and no login but Copilot's; the only other account it names is
    # the pipeline's, which opens the self-development pull requests and writes their state comments. It was
    # recorded before Gemini Code Assist joined (#1030), so it names CodeRabbit and Copilot only.
    ids = {int(found) for found in re.findall(r'"user":\s*\{\s*"id":\s*(\d+)', FIXTURE.read_text(encoding="utf-8"))}
    assert ids == set(rm.REVIEW_BOTS) - {176961590} | {PIPELINE["id"]}
    assert rm.review_bot({"id": 176961590, "login": "gemini-code-assist[bot]"}) == "gemini"


def test_the_gate_and_the_map_recognise_the_same_copilot_refusal():
    # The script imports nothing of src, so each keeps the pattern and the login, and this holds them together.
    from src.schedules import gate
    assert (gate.COPILOT_REVIEWER, gate.COPILOT_REFUSAL.pattern, gate.COPILOT_REFUSAL.flags) == (
        rm.COPILOT_REVIEWER, rm.COPILOT_REFUSAL.pattern, rm.COPILOT_REFUSAL.flags)


def test_every_read_changes_nothing_and_the_closed_issues_reach_back_over_the_widest_window():
    calls, queries = [], []

    def opener(request, timeout):
        calls.append((request.get_method(), request.full_url))
        if request.data is not None:
            queries.append(json.loads(request.data)["query"])
        return endless(request, timeout)

    data = rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-12-04", NOW)
    # The two levels add no request: the run keeps the budget the documentation states. GraphQL answers no GET, so
    # the merge states are asked for with a POST, of a query and never a mutation.
    assert {url for method, url in calls if method != "GET"} == {f"{rm.API}/graphql"}
    assert set(queries) == {rm.MERGE_QUERY} and re.match(r"query\(\$ids: \[ID!\]!\) \{", rm.MERGE_QUERY)
    assert "mutation" not in rm.MERGE_QUERY and data["requests"] == len(calls) <= rm.MAX_REQUESTS
    since = [urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("since") for _, url in calls
             if "/issues?" in url and "state=closed" in url]
    # The snapshot is two days old here, so the read reaches back seven days, as the Changes level needs.
    assert since[0] == ["2026-11-29T12:00:00Z"]
    calls.clear()
    rm.read_live(rm.GitHub("token", opener=opener), REPO, "2026-11-01", NOW)
    assert [urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("since") for _, url in calls
            if "/issues?" in url and "state=closed" in url][0] == ["2026-11-01T00:00:00Z"]


FAKE_DOM = """
class FakeNode {
  constructor(tag) { Object.assign(this, { tagName: tag, childNodes: [], dataset: {}, className: "", textContent: "" }); }
  appendChild(child) { this.childNodes.push(child); return child; }
  setAttribute(name, value) { this[name] = String(value); }
}
const document = { createElement: (tag) => new FakeNode(tag), createElementNS: (ns, tag) => new FakeNode(tag),
  createTextNode: (value) => ({ textContent: String(value) }) };
"""


STRIP_DRAW = """
const draw = (row) => {
  const svg = roundStrip(new FakeNode("div"), row);
  if (!svg) return null;
  const kids = (node, tag) => node.childNodes.filter((child) => child.tagName === tag);
  return { width: svg.width, columns: kids(svg, "g").map((group) => [kids(group, "rect").map((rect) => rect.class),
      kids(group, "title")[0].textContent]),
    slots: kids(svg, "rect").length, limit: kids(svg, "line").map((line) => line.x1) };
};
"""


def _strip_page():
    return FAKE_DOM + _page_constants("SVG_NS", "SEVERITIES") + _page_functions(
        "svgEl", "asList", "counted", "roundWords", "limitRounds", "roundsWords", "roundStrip") + STRIP_DRAW


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_strip_draws_each_round_by_severity_and_the_autodev_limit():
    rows = {str(row["number"]): row for row in build()["rounds"]}
    past = dict(rows["870"], rounds=rows["870"]["rounds"] + [dict(rows["870"]["rounds"][2], n=4)], count=4,
                pipeline_rounds=4)
    run = _strip_page() + f"""
const rows = {json.dumps(rows)};
process.stdout.write(JSON.stringify({{ held: draw(rows["870"]), moved: draw(rows["836"]), stacked: draw(rows["872"]),
  clean: draw(rows["835"]), past: draw({json.dumps(past)}), none: draw({{ rounds: [], limit: null }}),
  words: ["870", "871", "872", "836", "822"].map((number) => roundsWords(rows[number])),
  pastWords: roundsWords({json.dumps(past)}) }}));"""
    result = _node(run)
    path = "src/cooperation/service.py"
    assert result["held"] == {"width": "50", "slots": 0, "limit": ["48"], "columns": [
        [["rm-sev-high"], f"Round 1: 1 high in {path}"],
        [["rm-sev-medium", "rm-sev-low"], f"Round 2: 2 medium, 1 low in {path}"],
        [["rm-sev-high"], f"Round 3: 2 high in {path}"]]}
    # Not a self-development pull request: no limit and no empty slots.
    assert (result["moved"]["limit"], result["moved"]["slots"], len(result["moved"]["columns"])) == ([], 0, 3)
    # No round yet: the three rounds the autodev limit leaves, as empty slots before its line.
    assert result["stacked"] == {"width": "50", "slots": 3, "limit": ["48"], "columns": []}
    assert result["clean"]["columns"] == [[["rm-strip-clean"], "Round 1: no finding"]]
    # Past the limit, its line falls between the third and the fourth round.
    assert (result["past"]["width"], result["past"]["limit"], len(result["past"]["columns"])) == ("66", ["48"], 4)
    assert result["none"] is None
    assert result["words"] == [["3 rounds, the autodev limit", "warn"],
                               ["1 round read; the pipeline counts 2 of the autodev limit of 3", ""],
                               ["0 rounds of the autodev limit of 3", ""], ["3 rounds", ""], ["reviews not read", ""]]
    assert result["pastWords"] == ["4 rounds, past the autodev limit of 3", "danger"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_round_limit_is_judged_by_the_pipelines_count_on_a_row_read_whole_only():
    # The rounds read are not the count the gate stops at, and past a page bound they may lack the newest, so the
    # rounds left and the limit are drawn from the pipeline's own count on a complete row only (CodeRabbit on #962).
    rows = {str(row["number"]): row for row in build()["rounds"]}
    cases = {
        # #871's pipeline counts two rounds where one was read: one round is left, after the one read.
        "differ": rows["871"],
        # Its pipeline is at the limit though no bot round was read: no round is left to draw.
        "exhausted": dict(rows["872"], pipeline_rounds=3),
        # The rounds read may be cut, or the pipeline names no count: the rounds left are unknown.
        "cut": dict(rows["870"], complete=False),
        "unnamed": dict(rows["870"], pipeline_rounds=None),
        "cut_not_autodev": dict(rows["836"], complete=False),
    }
    run = _strip_page() + f"""
const cases = {json.dumps(cases)};
process.stdout.write(JSON.stringify(Object.fromEntries(Object.entries(cases).map(([name, row]) =>
  [name, {{ strip: draw(row), words: roundsWords(row), judged: limitRounds(row) }}]))));"""
    result = _node(run)
    assert result["differ"]["strip"] == {"width": "34", "slots": 1, "limit": ["32"],
                                         "columns": [[["rm-strip-clean"], "Round 1: no finding"]]}
    assert (result["differ"]["words"], result["differ"]["judged"]) == (
        ["1 round read; the pipeline counts 2 of the autodev limit of 3", ""], 2)
    assert result["exhausted"] == {"strip": None, "judged": 3,
                                   "words": ["0 rounds read; the pipeline counts 3, the autodev limit", "warn"]}
    assert (result["cut"]["strip"]["slots"], result["cut"]["strip"]["limit"], len(result["cut"]["strip"]["columns"]),
            result["cut"]["judged"]) == (0, [], 3, None)
    assert result["cut"]["words"] == ["at least 3 rounds read; the pipeline counts 3, rounds left unknown", ""]
    assert (result["unnamed"]["strip"]["slots"], result["unnamed"]["strip"]["limit"], result["unnamed"]["judged"]) == (
        0, [], None)
    assert result["unnamed"]["words"] == ["3 rounds, rounds left unknown", ""]
    assert (result["cut_not_autodev"]["words"], result["cut_not_autodev"]["judged"]) == (["at least 3 rounds", ""], None)
    # The summary's at the round limit tile counts the rows judged at or past the limit, as the chip does.
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    assert "rows.filter((row) => limitRounds(row) !== null && limitRounds(row) >= row.limit)" in script


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's own functions")
def test_the_changes_and_rounds_hashes_open_their_levels():
    run = _page_constants("app") + _page_functions("issueOf", "waveOf", "parseRoute") + f"""
app.data = {json.dumps(build())};
const route = (hash) => {{ globalThis.location = {{ hash }}; return parseRoute(); }};
process.stdout.write(JSON.stringify(["#changes", "#rounds", "#change", "#rounds/870"].map(route)));"""
    assert _node(run) == [{"view": "changes"}, {"view": "rounds"}, {"view": "map"}, {"view": "map"}]


def test_the_changes_and_rounds_rules_take_their_colours_from_the_theme_tokens():
    css = (TEMPLATES / "map.css").read_text(encoding="utf-8")
    own = css[css.index("   ROADMAP MAP"):]
    for selector in (".rm-change {", ".rm-feed {", ".wm-tiles[data-wrap]", ".rm-round-pr {", ".rm-sev-high {",
                     ".rm-strip-limit {", ".rm-strip-slot {", '.rm-key[data-key="limit"]::before'):
        assert selector in own
    rules = re.findall(r"(\.rm-(?:sev|strip|key)[^{]*)\{([^}]*)\}", own)
    assert rules and all("var(--" in body for _, body in rules if re.search(r"fill|stroke|background", body))
    script = (TEMPLATES / "map.js").read_text(encoding="utf-8")
    # The strip's colours come from its classes: the script names no colour.
    strip = re.search(r"  function roundStrip\(.*?\n  \}", script, re.S).group(0)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgb|hsl|fill:|stroke:", strip)

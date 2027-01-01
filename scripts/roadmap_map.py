"""Build the live roadmap map: parse docs/roadmap.md, read GitHub, write a static site.

The site is the page under ``scripts/templates/roadmap-map/`` plus ``data.json``, which this
script derives from the roadmap document and from read-only GitHub requests: the open
issues, the issues closed since the roadmap's snapshot date, the open pull requests into any
branch (of which it keeps those into ``dev`` and the autodev ones stacked on them), the pull
requests into ``dev`` closed up to 90 days before it, the last promotion of ``dev`` to ``main``,
the cloud autodev pipeline's marked comments, the check runs, reviews and review comments of
the open pull requests toward ``dev`` that members opened, and what stops the merge of each open
pull request toward ``dev``. It refuses a repository that is not public, because the site is. The
page fetches nothing from GitHub itself. Standard library only, so the Pages workflow needs no
install step.

    # Live, as the workflow runs it (GITHUB_TOKEN read from the environment):
    python scripts/roadmap_map.py --repo IEZhu/Agents --out _site
    # Offline, from the committed fixture, for a local preview:
    python scripts/roadmap_map.py --fixture tests/fixtures/roadmap_map/github.json --out /tmp/roadmap-site

docs/roadmap-map.md documents the stage rules and the data this script reads.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "scripts" / "templates" / "roadmap-map"
SITE_FILES = ("index.html", "map.css", "map.js", "favicon.svg")
# The shape of data.json. In 2, owner_pulls lists every pull request of the owner's with its ready flag; in 1
# it listed only those ready to merge. A page draws only the schema it was written for, so a page still open
# from before the change never takes every listed pull request as ready, nor a newer page the older list as
# none ready.
SCHEMA = 3

API = "https://api.github.com"
# One run stays far below the 1,000 requests per hour per repository that GITHUB_TOKEN gets.
MAX_REQUESTS = 80
# The pages each list may take. With the repository read twice, three reads for each of CHECKED_PULLS pull
# requests and the merge states asked for once and again after each of MERGE_PAUSES, a run at every bound makes
# 73 requests, which leaves 7 of MAX_REQUESTS for redirects: a bound raised past that needs another lowered, or
# a larger budget.
PAGE_BOUNDS = {"open_issues": 6, "closed_issues": 3, "open_pulls": 2, "closed_pulls": 5, "main_pulls": 1,
               "promotions": 1, "comments": 10, "close_reports": 1, "risks": 1}
COMMENT_DAYS = 14
# Pull requests merged into dev stay the evidence of a delivered issue until the issue is closed, which
# can be long after the roadmap's snapshot, so closed pull requests are read this far before it.
PULL_LOOKBACK_DAYS = 90
# The open pull requests toward dev that members opened, not drafts, are checked: the self-development
# ones first, then those updated most recently, at most this many, with three requests each: the check
# runs on the head, the reviews and the review comments.
CHECKED_PULLS = 12
# What stops the merge of an open pull request, asked of GitHub's GraphQL API in one query for all of them. GitHub
# works out whether a pull request merges only once it is asked, says UNKNOWN until then, and starts over after
# every push to dev. So the build asks again after each of these pauses, in seconds, while one is unknown, but
# starts no pause that would end more than MERGE_LIMIT seconds after its first request.
MERGE_PAUSES = (4, 8, 15, 30)
MERGE_LIMIT = 90
MERGE_UNKNOWN = "merge state not known yet"
MERGE_ASKED = 100  # The ids one query may name.
MERGE_NAMES = 3  # The failed checks a card names; the rest are counted.
# GraphQL has no GET, so this one read is a POST; it is a query, which changes nothing.
MERGE_QUERY = """query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on PullRequest {
      number state mergeable reviewDecision headRefOid baseRefName
      reviewThreads(first: 100) { totalCount nodes { isResolved } }
      statusCheckRollup { contexts(first: 100) { totalCount nodes {
        __typename
        ... on CheckRun { name status conclusion startedAt
          checkSuite { app { slug } workflowRun { event workflow { name } } } }
        ... on StatusContext { context state }
      } } }
    }
  }
}"""
# Ready to merge: every check run on the head concluded one of these; neutral, cancelled, queued and
# running are not green.
CHECK_PASSED = frozenset({"success", "skipped"})
CHECK_FAILED = frozenset({"failure", "timed_out", "action_required", "startup_failure", "stale"})
# A check that ended with none of these stops a merge. Unlike CHECK_PASSED it has neutral, which GitHub's own
# rollup counts as passed, and with which CodeRabbit ends a review that its rate limit stopped.
CHECK_HARMLESS = CHECK_PASSED | {"neutral"}
CODERABBIT_CHECK = ("CodeRabbit", "coderabbitai")  # the check run's name and its GitHub App's slug
# A bot account's fixed login, matched to recognise Copilot's reviews; no login is ever published.
COPILOT_REVIEWER = "copilot-pull-request-reviewer[bot]"
# How Copilot opens an answer that it could not review, which GitHub records as a review of the head with a body.
# The reason that follows, a quota or an error, changes its wording and is left out here: src/cooperation/quota.py
# knows the quota ones, for the pause they start. src/schedules/gate.py has the same pattern; a test compares them.
COPILOT_REFUSAL = re.compile(r"\s*Copilot (?:encountered an error and )?was unable to review this pull request\b")
HEAD_SHA = re.compile(r"[0-9a-f]{40}")
# The default of max_bot_rounds, the autodev flows' bot-round limit, past which the gate never resumes a pull
# request. The runner's configuration is private, so the map assumes it unless a state comment names its own.
BOT_ROUND_LIMIT = 3
# The label the autodev pipeline sets on an issue it stopped on and that needs the owner.
OWNER_HOLD_LABEL = "autodev:blocked"
RECENT_RISK_DAYS = 7
# The Changes level: what changed in the CHANGE_DAYS before the build, the widest window the page offers;
# the page cuts the narrower ones from it. At most CHANGE_LIMIT events, newest first.
CHANGE_DAYS = 7
CHANGE_WINDOWS = (1, 3, 7)
CHANGE_LIMIT = 300
CHANGE_KINDS = ("pull_merged", "pull_opened", "issue_opened", "issue_closed", "close_report", "risk", "pipeline",
                "state_report", "decision")
# The review statuses of a state comment that the Changes level reports when a pull request turns to one: as a
# pipeline change when its pipeline wrote it, else as an unverified state report (change_feed).
PIPELINE_STATUSES = ("blocked", "waiting_bots", "complete", "complete_with_followups")
# A member's comment records a decision when its first line opens with one of these phrases, as
# docs/roadmap-map.md lists them: the owner's decision ("Owner's decision", "The owner decided"), a verdict
# alone or after the owner ("Approved", "The owner rejected"), or "Decision:" or "Decided:".
DECISION = re.compile(r"(?:(?:the\s+)?owner(?:['’]s|s['’]?)?\s+)?(?:approved|accepted|rejected|declined|chose)\b"
                      r"|(?:the\s+)?owner(?:['’]s|s['’]?)?\s+(?:decisions?|decided)\b"
                      r"|decisions?\s*:|decided\s*:", re.IGNORECASE)
MENTION = re.compile(r"(?<![\w.])@[\w-]+(?:\[bot\])?")
# Characters that steer how text is drawn and none of which a check name needs: controls and bidirectional marks.
STEERING = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
# The Review rounds level. The review bots by their numeric account ids, which never change: GitHub names
# Copilot's account one way on a review and another on an inline comment, so the id is what is matched.
# src/schedules/gate.py allowlists the same accounts; Gemini Code Assist joined on 2026-12-23. Its review
# counts as a round here, but bot_state still reads only CodeRabbit and Copilot (docs/roadmap-map.md).
REVIEW_BOTS = {136622811: "coderabbit", 175728472: "copilot", 176961590: "gemini"}
# Each bot's own severity words, in four bands: CodeRabbit labels a finding Critical, Major, Minor, Trivial or
# Nitpick, Copilot names high, medium or low.
SEVERITY_BANDS = {"critical": "high", "major": "high", "high": "high", "minor": "medium", "medium": "medium",
                  "trivial": "low", "nitpick": "low", "info": "low", "low": "low"}
SEVERITIES = ("high", "medium", "low", "unrated")
# Rounds in a row with findings in one file or directory that flag a pull request: the review flow reads
# repeated findings in one component as a sign of its design.
REPEAT_ROUNDS = 3
# The files data.json lists for a round, those with the most findings first. The repeated path is found on
# every file of each round before the list is cut, so a path that ranks past the cut is still flagged.
ROUND_FILES = 20
# The characters of a path data.json shows, its runs of white space collapsed. The repeated path is found on each
# path as its findings name it, so files whose names differ only past the cut or in their spaces stay apart.
PATH_SHOWN = 200
# A label stands between letters' ends, also inside Markdown emphasis such as _Minor_.
CODERABBIT_LABEL = re.compile(r"(?<![A-Za-z])(critical|major|minor|trivial|nitpick|info)(?![A-Za-z])", re.IGNORECASE)
# A severity badge's alt text, or the severity comment of an architecture note.
CODERABBIT_BADGE = re.compile(r'(?:alt="|<!--\s*severity:\s*)(critical|major|minor|trivial|nitpick|info)(?=["\s-])',
                              re.IGNORECASE)
# A CodeRabbit review body lists what it could not post inline under severity groups, each finding with its
# file or as an architecture note, and other architecture notes each with a severity badge. Inline ones are
# counted from their threads.
CODERABBIT_BODY = re.compile(
    r'<summary><sub>[^\n]{0,4000}?alt="(?P<group>[A-Za-z]+)"[^\n]{0,4000}?</summary>'
    r'|<li><div><strong>[^\n]{0,2000}?</strong></div>\s*<div><code>(?P<path>[^<\n]{1,300})</code>'
    r'|(?P<item><li>)?<!-- actionable-architecture-row:start -->(?P<row>.{0,20000}?)'
    r'<!-- actionable-architecture-row:end -->(?P<inline>\s*(?:<em>|[_*])?\s*Also flagged inline\b)?', re.S)
# A Copilot review body lists its open findings, each with a severity image and a link to its thread.
COPILOT_ITEM = re.compile(r'alt="(high|medium|low) severity"[^\n]{0,2000}?#discussion_r(\d{1,20})\b', re.IGNORECASE)

MARKER = "<!-- autodev -->"
SELECTION_MARKER = "<!-- autodev:selection -->"
STATE_PREFIX = "<!-- autodev:state "
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
AUTODEV_LABELS = ("autodev", "autodev:ready", "autodev:next", "autodev:in-progress", "autodev:blocked",
                  "autodev:risk", "autodev:skip", "autodev:close-report")
REVIEW_COMPLETE = frozenset({"complete", "complete_with_followups"})

STAGES = ("queued", "ready", "next", "in_progress", "in_review", "waiting_for_owner", "in_dev", "done",
          "dropped", "blocked")
# The rules in the order they are tried; the first that matches decides the stage. Rule 4 gives blocked instead
# while something stops the merge of the pull request it picks (merge_view).
RULES = (
    (1, "closed_not_planned", "dropped"),
    (2, "closed", "done"),
    (3, "merged_pr", "in_dev"),
    (4, "owner_review", "waiting_for_owner"),
    (5, "open_pr", "in_review"),
    (6, "in_progress", "in_progress"),
    (7, "label_blocked", "blocked"),
    (8, "label_next", "next"),
    (9, "label_ready", "ready"),
    (10, "queued", "queued"),
)

# Issue numbers are bounded to nine digits, so text from a pull request can never hand int() a number
# it refuses; a reference qualified with another repository is captured so it can be dropped.
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+([\w.-]+/[\w.-]+)?#(\d{1,9})\b",
                     re.IGNORECASE)
PART_OF = re.compile(r"\bpart\s+of:?\s+([\w.-]+/[\w.-]+)?#(\d{1,9})\b", re.IGNORECASE)
# A reference that says the pull request does not finish the issue it names.
NOT_CLOSING = re.compile(r"\b(?:part\s+of|refs?|references|related\s+to):?\s+([\w.-]+/[\w.-]+)?#(\d{1,9})\b",
                         re.IGNORECASE)
BRANCH = re.compile(r"^claude/(?:issue|autodev)-(\d{1,9})(?:-|$)")
# A self-development pull request: the label autodev and a branch of this form in the repository itself.
SELF_DEVELOPMENT_BRANCH = re.compile(r"^claude/autodev-\d{1,9}(?:-|$)")
# The first line of a pipeline comment that says a stack update could not be merged.
STACK_HELD = re.compile(r"(?:\*\*)?\s*(?:autodev:\s*)?stack update held\b", re.IGNORECASE)
RESET_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z")
ISSUE_REF = re.compile(r"(?<![\w/])#(\d{1,9})\b")
CLOSE_REPORT_TITLE = re.compile(r"^Close report:\s*#(\d{1,9})(?!\d)\s*(.*)$")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class RoadmapError(ValueError):
    """docs/roadmap.md lacks a part the map is built from."""


class SourceError(RuntimeError):
    """A GitHub read failed or would exceed its bounds."""


class RefusedError(SourceError):
    """GitHub refused a read to this token or for its rate limit, or the run's own budget did: asking again at
    once changes nothing."""


# --- docs/roadmap.md ------------------------------------------------------------------------------

def _section(text: str, heading: str) -> str:
    """The body of a `## heading` section, up to the next level-2 heading."""
    match = re.search(rf"^## {re.escape(heading)}[ \t]*$", text, re.MULTILINE)
    if not match:
        raise RoadmapError(f"docs/roadmap.md has no '## {heading}' section")
    rest = text[match.end():]
    end = re.search(r"^## ", rest, re.MULTILINE)
    return rest[:end.start()] if end else rest


def _subsections(body: str) -> list[tuple[str, str]]:
    """The `### title` subsections of a section, as (title, body) pairs."""
    parts = re.split(r"^### (.+?)[ \t]*$", body, flags=re.MULTILINE)
    return [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]


def _table_rows(body: str) -> list[list[str]]:
    """Rows of the Markdown tables in a block, without header and separator rows."""
    rows = []
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells if cell):
            continue
        rows.append(cells)
    # The first row of each table is its header; tables here have distinct first header cells.
    return [row for row in rows if row[0] not in {"Wave", "Theme", "Measurement", "Cause"}]


def _paragraphs(body: str) -> list[str]:
    return [" ".join(part.split()) for part in re.split(r"\n\s*\n", body.strip()) if part.strip()]


def _numbers(text: str) -> list[int]:
    return [int(number) for number in ISSUE_REF.findall(text)]


def parse_roadmap(text: str) -> dict:
    """The waves, themes and snapshot figures of docs/roadmap.md, read from its own text."""
    title_match = re.search(r"^# (.+)$", text, re.MULTILINE)
    status_match = re.search(r"^\*\*Status:\*\*(.+)$", text, re.MULTILINE)
    status = status_match.group(1) if status_match else ""
    snapshot = DATE.search(status)
    if not snapshot:
        raise RoadmapError("docs/roadmap.md has no snapshot date in its Status line")
    figures = {row[0]: row[1] for row in _table_rows(_section(text, "What the numbers say")) if len(row) >= 2}
    open_then = re.search(r"(\d+)", figures.get("Open issues", "")) or re.search(r"snapshot of the (\d+) issues", status)
    rate = re.search(r"\d+(?:\.\d+)?", figures.get("Planned rate of this map", ""))

    waves_body = _section(text, "Waves")
    waves = []
    for row in _table_rows(waves_body):
        if len(row) < 5 or not re.fullmatch(r"W\d+", row[0]):
            continue
        dates = DATE.findall(row[2])
        if len(dates) != 2 or not row[4].isdigit():
            raise RoadmapError(f"docs/roadmap.md: the Waves row of {row[0]} has no dates or count")
        waves.append({"id": row[0], "level": row[1], "start": dates[0], "end": dates[1], "theme": row[3],
                      "planned": int(row[4]), "title": row[3], "summary": "", "lead": [], "carried": 0,
                      "themes": [], "issues": []})
    if not waves:
        raise RoadmapError("docs/roadmap.md: the Waves table has no rows")
    by_id = {wave["id"]: wave for wave in waves}
    for heading, body in _subsections(waves_body):
        match = re.match(r"(W\d+)\s+—\s+(.+?)\s+\(level\s+(\w+)\)$", heading)
        if not match or match.group(1) not in by_id:
            continue
        wave = by_id[match.group(1)]
        wave["title"] = match.group(2)
        carried = re.search(r"(\d+) carried into (W\d+)", body)
        wave["carried"] = int(carried.group(1)) if carried else 0
        lead_block = body.split("Lead issues:", 1)
        wave["lead"] = [{"number": int(number), "title": title.strip()}
                        for number, title in re.findall(r"^- #(\d+) — (.+)$", lead_block[1] if len(lead_block) > 1 else "",
                                                        re.MULTILINE)]
        prose = [paragraph for paragraph in _paragraphs(lead_block[0])
                 if not re.match(r"\d{4}-\d{2}-\d{2} to ", paragraph)]
        wave["summary"] = prose[0] if prose else ""

    themes_body = _section(text, "Themes and coverage")
    themes = []
    for row in _table_rows(themes_body):
        if len(row) < 4 or not row[1].isdigit() or not re.fullmatch(r"W\d+", row[3]):
            continue
        themes.append({"name": row[0], "planned": int(row[1]), "level": row[2], "wave": row[3], "summary": "",
                       "issues": []})
    if not themes:
        raise RoadmapError("docs/roadmap.md: the Themes and coverage table has no rows")
    # The page draws a theme's issues in its wave's board, so a wave the table lacks would leave
    # them nowhere; a wave that names no theme, such as W6's reserve, is fine.
    unknown = sorted({theme["wave"] for theme in themes} - set(by_id))
    if unknown:
        raise RoadmapError(f"docs/roadmap.md: themes name waves the Waves table lacks: {', '.join(unknown)}")
    theme_by_name = {theme["name"]: theme for theme in themes}
    for heading, body in _subsections(themes_body):
        theme = theme_by_name.get(heading)
        if theme is None:
            continue
        paragraphs = _paragraphs(body)
        listing = [p for p in paragraphs if re.fullmatch(r"#\d+(?:,\s*#\d+)*\.?", p)]
        theme["issues"] = _numbers(listing[0]) if listing else []
        prose = [p for p in paragraphs if p not in listing]
        theme["summary"] = prose[0] if prose else ""

    exception = re.search(r"W0 names take W0[^(]*\(([^)]*)\)", themes_body)
    w0 = _numbers(exception.group(1)) if exception else [lead["number"] for lead in by_id.get("W0", {}).get("lead", [])]
    notes = []
    if not exception:
        notes.append("The W0 exception sentence was not found; W0 takes its lead issues instead.")

    seen: dict[int, str] = {}
    for theme in themes:
        for number in theme["issues"]:
            if number in seen:
                notes.append(f"#{number} is listed under both {seen[number]} and {theme['name']}; the first wins.")
            else:
                seen[number] = theme["name"]
        if len(theme["issues"]) != theme["planned"]:
            notes.append(f"{theme['name']} lists {len(theme['issues'])} issues; its table row says {theme['planned']}.")
    w0_set = set(w0)
    for wave in waves:
        if wave["id"] == "W0":
            wave["issues"] = list(dict.fromkeys(w0))
            continue
        wave["themes"] = [theme["name"] for theme in themes if theme["wave"] == wave["id"]]
        members = [number for theme in themes if theme["wave"] == wave["id"] for number in theme["issues"]
                   if number not in w0_set and seen.get(number) == theme["name"]]
        wave["issues"] = sorted(dict.fromkeys(members))
    return {
        "title": title_match.group(1).strip() if title_match else "Roadmap",
        "snapshot": snapshot.group(0),
        "open_at_snapshot": int(open_then.group(1)) if open_then else None,
        "rate_per_week": float(rate.group(0)) if rate else None,
        "waves": waves,
        "themes": themes,
        "w0": list(dict.fromkeys(w0)),
        "notes": notes,
    }


def issue_places(roadmap: dict) -> dict[int, dict]:
    """Every number the roadmap names: its wave, its theme, and whether its wave leads with it."""
    places: dict[int, dict] = {}
    for theme in roadmap["themes"]:
        for number in theme["issues"]:
            places.setdefault(number, {"theme": theme["name"], "wave": theme["wave"], "lead": False})
    for number in roadmap["w0"]:
        places.setdefault(number, {"theme": None, "wave": "W0", "lead": False})["wave"] = "W0"
    for wave in roadmap["waves"]:
        for lead in wave["lead"]:
            place = places.get(lead["number"])
            if place and place["wave"] == wave["id"]:
                place["lead"] = True
    return places


# --- GitHub reads ---------------------------------------------------------------------------------

def _next_link(header: str) -> str | None:
    for part in (header or "").split(","):
        match = re.match(r'\s*<([^>]+)>;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


class SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within api.github.com: urllib copies every header, the token included,
    onto the redirected request, so a redirect anywhere else would hand the token to that host.
    Each redirect followed is one more request, so it is reported to on_redirect to be counted."""

    def __init__(self, on_redirect=None):
        super().__init__()
        self.on_redirect = on_redirect

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not target.startswith(API + "/"):
            raise SourceError(f"refusing a redirect outside {API}: {target.split('?')[0]}")
        if self.on_redirect is not None:
            self.on_redirect()
        return super().redirect_request(req, fp, code, msg, headers, target)


class GitHub:
    """Read-only REST pages and GraphQL queries with a hard request budget, redirects included; the token
    never leaves api.github.com."""

    def __init__(self, token: str, max_requests: int = MAX_REQUESTS, opener=None):
        self.token = token
        self.max_requests = max_requests
        self.requests = 0
        self.opener = opener or urllib.request.build_opener(SameHostRedirects(self._spend)).open

    def _spend(self):
        """Count one request against the budget, or refuse it."""
        if self.requests >= self.max_requests:
            raise RefusedError(f"request budget of {self.max_requests} reached")
        self.requests += 1

    def _read(self, url: str, payload: dict | None = None):
        """The JSON that a GET of url answers, or a POST of payload when one is given, and the next page's link."""
        if not url.startswith(API + "/"):
            raise SourceError(f"refusing to send the token outside {API}: {url}")
        self._spend()
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {self.token}", "User-Agent": "roadmap-map"}
            | ({} if payload is None else {"Content-Type": "application/json"}),
            data=None if payload is None else json.dumps(payload).encode("utf-8"))
        try:
            with self.opener(request, timeout=30) as response:
                body = json.load(response)
                link = response.headers.get("Link", "")
        except Exception as error:  # noqa: BLE001 - every failure ends the read with its reason
            refused = isinstance(error, urllib.error.HTTPError) and error.code in (401, 403, 429)
            raise (RefusedError if refused else SourceError)(
                f"{request.get_method()} {url.split('?')[0]} failed: {error}") from error
        return body, _next_link(link)

    def graphql(self, query: str, variables: dict) -> tuple[dict, list[dict]]:
        """The data that answers one GraphQL query, and the errors GitHub gave for parts of it."""
        body, _ = self._read(f"{API}/graphql", {"query": query, "variables": variables})
        body = body if isinstance(body, dict) else {}
        errors = [error for error in body.get("errors") or [] if isinstance(error, dict)]
        if not isinstance(body.get("data"), dict):
            kinds = sorted({_text(error.get("type") or error.get("message"), 80) for error in errors})
            refused = any(error.get("type") in ("FORBIDDEN", "INSUFFICIENT_SCOPES", "RATE_LIMITED") for error in errors)
            raise (RefusedError if refused else SourceError)(
                f"POST {API}/graphql gave no data: {', '.join(kinds) or 'no error named'}")
        return body["data"], errors

    def item(self, path: str) -> dict:
        """One object, such as the repository itself."""
        body, _ = self._read(f"{API}{path}")
        if not isinstance(body, dict):
            raise SourceError(f"GET {path} did not return an object")
        return body

    def pages(self, path: str, params: dict, max_pages: int, stop=None) -> tuple[list, bool]:
        """Items of up to max_pages pages; True when more pages were left unread."""
        url = f"{API}{path}?{urllib.parse.urlencode(params)}"
        items: list = []
        for _ in range(max_pages):
            page, following = self._read(url)
            if not isinstance(page, list):
                raise SourceError(f"GET {url.split('?')[0]} did not return a list")
            items.extend(page)
            if not following or (stop and stop(page)):
                return items, False
            url = following
        return items, True


def merge_known(answer) -> bool:
    """Whether asking GitHub again would add nothing: it said whether the pull request merges, or failed on that
    field, or the pull request is not open: refused whole it has no state, and of a merged or closed one GitHub
    says UNKNOWN for good."""
    return isinstance(answer, dict) and (answer.get("mergeable") in ("MERGEABLE", "CONFLICTING")
                                         or "mergeable" in answer.get("unread", ()) or answer.get("state") != "OPEN")


def read_merge_states(github: GitHub, pulls: list[dict], timer=None) -> tuple[dict[str, dict], list[int], str]:
    """GitHub's answers to MERGE_QUERY for these pull requests by number, the numbers of those it still had not
    worked out when the asking ended, and why an answer is missing, or ''.

    Every request asks for all of them again, and its answer replaces the one before it whole, so what is published
    is one moment's answer. A failed request is
    made again after the pause like an unknown state; a refused one is not, since asking again changes nothing,
    and leaves nothing to wait for. timer: the time module, or a stand-in with its monotonic and sleep."""
    timer = timer or time
    ids = {pull["node_id"]: pull["number"] for pull in pulls[:MERGE_ASKED] if isinstance(pull.get("node_id"), str)}
    answers: dict[str, dict] = {}
    if not ids:
        return answers, [], ""
    problem, deadline = "", timer.monotonic() + MERGE_LIMIT
    for pause in (*MERGE_PAUSES, None):
        try:
            data, errors = github.graphql(MERGE_QUERY, {"ids": list(ids)})
        except RefusedError as error:
            return answers, [], str(error)
        except SourceError as error:
            problem = str(error)
        else:
            # Also for a pull request this answer has none for: a field that may not be null and failed takes the
            # whole of it away, and what an earlier answer said may be of a head pushed to since.
            problem, answers = "", {}
            nodes = data.get("nodes") if isinstance(data.get("nodes"), list) else []
            paths = [error["path"] for error in errors if isinstance(error.get("path"), list)]
            for index, (number, node) in enumerate(zip(ids.values(), nodes)):
                # A field GitHub refused or failed on is null in its answer, which must not read as none. The
                # workflow run of a check only tells its re-runs apart (head_checks), so its loss is one of its own.
                unread = sorted({"workflowRun" if path[-1] == "workflowRun" else str(path[2])
                                 for path in paths if path[:2] == ["nodes", index] and len(path) > 2})
                if isinstance(node, dict) and node.get("number") == number:
                    answers[str(number)] = dict(node, unread=unread) if unread else node
                elif ["nodes", index] in paths:
                    answers[str(number)] = {"number": number, "refused": True}
        if all(merge_known(answers.get(str(number))) for number in ids.values()):
            return answers, [], problem
        if pause is None or timer.monotonic() + pause > deadline:
            break
        timer.sleep(pause)
    return answers, [number for number in ids.values() if not merge_known(answers.get(str(number)))], problem


def is_promotion(pull: dict, repo: str) -> bool:
    """A merged pull request from this repository's own dev, not from a fork's branch of that name.

    The head repository must be named: GitHub reports none for a fork that was deleted, and such a
    pull request is not this repository's promotion either."""
    head = pull.get("head") or {}
    name = (head.get("repo") or {}).get("full_name")
    return bool(pull.get("merged_at") and head.get("ref") == "dev"
                and isinstance(name, str) and name.lower() == repo.lower())


def require_public(about: dict, repo: str) -> None:
    if about.get("private") is not False or about.get("visibility", "public") != "public":
        raise SourceError(f"{repo} is not a public repository; the map publishes only public data")


def pulls_since(snapshot: str) -> str:
    """The oldest close time of a pull request into dev that the map still reads."""
    start = dt.datetime.strptime(snapshot, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    return _iso(start - dt.timedelta(days=PULL_LOOKBACK_DAYS))


def read_live(github: GitHub, repo: str, snapshot: str, now: dt.datetime, timer=None) -> dict:
    """The GitHub reads of one run. timer: read_merge_states's, which waits between its requests."""
    base = f"/repos/{repo}"
    since_snapshot = f"{snapshot}T00:00:00Z"
    since_changes = _iso(now - dt.timedelta(days=CHANGE_DAYS))
    # The closed issues reach back to the snapshot, or to the Changes level's widest window when the snapshot
    # is younger than it.
    since_closed = min(since_snapshot, since_changes)
    since_pulls = pulls_since(snapshot)
    # The site is public, so only a public repository's issues, pull requests and comments may go on it.
    require_public(github.item(base), repo)
    since_comments = _iso(now - dt.timedelta(days=COMMENT_DAYS))
    truncated = []

    def read(name, path, params, stop=None):
        items, more = github.pages(path, params, PAGE_BOUNDS[name], stop)
        # Every list cut at its bound is named on the map; a stop condition that was met is not a cut.
        if more:
            truncated.append(name)
        return items

    def reaches_past_window(page):
        # The Changes level takes its merges into main from this list: it comes newest update first, and a pull
        # request is never updated before it merges.
        return any((pull.get("updated_at") or "") < since_changes for pull in page)

    data = {
        "open_issues": read("open_issues", f"{base}/issues", {"state": "open", "per_page": 100}),
        "closed_issues": read("closed_issues", f"{base}/issues",
                              {"state": "closed", "since": since_closed, "per_page": 100}),
        # Newest update first, like the closed ones: only PAGE_BOUNDS pages are read, and the pull requests
        # waiting for the owner are picked from them by their latest update. Every base: an autodev pull
        # request stacked on another targets that one's branch, and pulls_toward_dev keeps the ones that
        # reach dev.
        "open_pulls": read("open_pulls", f"{base}/pulls",
                           {"state": "open", "sort": "updated", "direction": "desc", "per_page": 100}),
        "closed_pulls": read("closed_pulls", f"{base}/pulls",
                             {"state": "closed", "base": "dev", "sort": "updated", "direction": "desc", "per_page": 100},
                             stop=lambda page: any((p.get("updated_at") or "") < since_pulls for p in page)),
        "main_pulls": read("main_pulls", f"{base}/pulls",
                           {"state": "closed", "base": "main", "sort": "updated", "direction": "desc", "per_page": 30},
                           stop=reaches_past_window),
        # The last promotion has a request of its own: any update moves an older pull request into main up the
        # list above, and enough of them push the promotion off its page. GitHub keeps one pull request of a
        # branch into another open at a time, so promotions merge in the order they were created.
        "promotions": read("promotions", f"{base}/pulls",
                           {"state": "closed", "base": "main", "head": f"{repo.split('/')[0]}:dev", "sort": "created",
                            "direction": "desc", "per_page": 5},
                           stop=lambda page: any(is_promotion(pull, repo) for pull in page)),
        "comments": read("comments", f"{base}/issues/comments",
                         {"since": since_comments, "sort": "updated", "direction": "desc", "per_page": 100}),
        "close_reports": read("close_reports", f"{base}/issues",
                              {"labels": "autodev:close-report", "state": "all", "sort": "created", "direction": "desc",
                               "per_page": 100}),
        "risks": read("risks", f"{base}/issues", {"labels": "autodev:risk", "state": "open", "per_page": 50}),
        "check_runs": {},
        "reviews": {},
        "review_comments": {},
    }
    # Three reads for each pull request the cheap filters leave, before the visibility check below like
    # every other read. A page that does not hold everything is named on the map like a cut list.
    candidates, _ = checked_pull_candidates(data, repo)
    for pull in candidates:
        number, head = pull["number"], pull["head"]["sha"]
        runs = github.item(f"{base}/commits/{head}/check-runs?per_page=100")
        listed = runs.get("check_runs")
        if isinstance(listed, list) and isinstance(runs.get("total_count"), int) and runs["total_count"] > len(listed):
            truncated.append(f"check runs of #{number}")
        data["check_runs"][head] = runs
        reviews, more = github.pages(f"{base}/pulls/{number}/reviews", {"per_page": 100}, 1)
        if more:
            truncated.append(f"reviews of #{number}")
        data["reviews"][str(number)] = reviews
        # The review comments give the findings of each round; REST says nothing about a thread's resolution,
        # which the merge states below do.
        comments, more = github.pages(f"{base}/pulls/{number}/comments", {"per_page": 100}, 1)
        if more:
            truncated.append(f"review comments of #{number}")
        data["review_comments"][str(number)] = comments
    # Last, so that the newest thing the page says is what stops a merge: of every open pull request toward dev,
    # since one query answers for all of them. Each answer names the head and the base it is about, so a pull
    # request pushed to or retargeted during the reads above never passes for ready (merge_view).
    toward = pulls_toward_dev(data["open_pulls"], repo)
    pulls = [pull for pull in data["open_pulls"] if pull.get("number") in toward]
    if len(pulls) > MERGE_ASKED:
        truncated.append("merge states")
    data["merge_states"], data["merge_pending"], data["merge_problem"] = read_merge_states(github, pulls, timer)
    # Visibility can change while the lists are read: check it again, so nothing read from a repository
    # that stopped being public reaches the site.
    require_public(github.item(base), repo)
    data["truncated"] = truncated
    data["requests"] = github.requests
    data["complete"] = True
    data["comments_since"] = since_comments
    return data


def read_fixture(path: Path) -> dict:
    fixture = json.loads(path.read_text(encoding="utf-8"))
    data = {name: list(fixture.get(name, [])) for name in PAGE_BOUNDS}
    # The answers of the three reads per checked pull request: check runs by head, reviews and review
    # comments by number.
    data["check_runs"] = dict(fixture.get("check_runs", {}))
    data["reviews"] = dict(fixture.get("reviews", {}))
    data["review_comments"] = dict(fixture.get("review_comments", {}))
    # GitHub's answers to MERGE_QUERY by number, as read_merge_states keeps them.
    data["merge_states"] = dict(fixture.get("merge_states", {}))
    data["merge_pending"], data["merge_problem"] = [], ""
    data["truncated"] = []
    data["requests"] = 0
    data["complete"] = bool(fixture.get("complete", False))
    data["comments_since"] = fixture.get("comments_since")
    data["now"] = fixture.get("now")
    return data


# --- derivation -----------------------------------------------------------------------------------

def _iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value, limit: int = 300) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _url(value, repo: str) -> str | None:
    """A github.com link of this repository, or nothing: the page follows no other link."""
    if isinstance(value, str) and value.startswith(f"https://github.com/{repo}/"):
        return value
    return None


def _labels(item: dict) -> list[str]:
    return [label.get("name", "") if isinstance(label, dict) else str(label) for label in item.get("labels") or []]


def close_report_title(item: dict) -> re.Match | None:
    """The title match of a close report, or None when the issue fails a report's checks: its
    title, a trusted autodev author, the label, and being an issue (the issues endpoint lists pull
    requests too)."""
    match = CLOSE_REPORT_TITLE.match(item.get("title") or "")
    if (not match or not trusted(item) or "autodev:close-report" not in _labels(item)
            or "pull_request" in item):
        return None
    return match


def trusted(item: dict) -> bool:
    """A pipeline comment or issue: the marker opens its body and its author belongs to the repository."""
    body = (item.get("body") or "").replace("\r\n", "\n")
    return (item.get("author_association") in TRUSTED_ASSOCIATIONS
            and (body == MARKER or body.startswith(MARKER + "\n")))


def _number_from_url(url: str | None) -> int | None:
    match = re.search(r"/(?:issues|pull)/(\d+)$", url or "")
    return int(match.group(1)) if match else None


def summarise_findings(value) -> str:
    if isinstance(value, dict):
        parts = [f"{_text(key, 30)} {_text(count, 30)}" for key, count in list(value.items())[:8]]
        return ", ".join(parts) if parts else "none"
    if isinstance(value, list):
        return f"{len(value)} listed"
    if value is None:
        return ""
    return _text(value, 120)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def findings_open(value) -> bool:
    """Whether a state's findings name any: a list of finding ids, or counts by severity. Text says
    nothing countable, so it counts as none."""
    if isinstance(value, list):
        return bool(value)
    if isinstance(value, dict):
        return any(_is_int(count) and count > 0 for count in value.values())
    return False


def parse_state(body: str) -> dict | None:
    """The `<!-- autodev:state {JSON} -->` block: its fields, or why it cannot be read; None without one."""
    lines = body.replace("\r\n", "\n").split("\n")
    for line in lines[1:]:
        if not line.startswith(STATE_PREFIX):
            continue
        raw = line[len(STATE_PREFIX):]
        try:
            value, end = json.JSONDecoder().raw_decode(raw)
        except RecursionError:
            return {"unreadable": True, "error": "state JSON is nested too deeply"}
        except ValueError as error:
            return {"unreadable": True, "error": _text(f"state JSON: {error}", 160)}
        if raw[end:].strip() != "-->":
            return {"unreadable": True, "error": "state block does not end with -->"}
        if not isinstance(value, dict):
            return {"unreadable": True, "error": "state JSON is not an object"}
        rounds, limit = value.get("rounds"), value.get("max_bot_rounds")
        return {"unreadable": False, "head": _text(value.get("head"), 40),
                "next_attempt": _text(value.get("next_attempt"), 40),
                "rounds": rounds if _is_int(rounds) else None,
                # The pipeline's own bot-round limit, when the state names one (round_limit).
                "max_bot_rounds": limit if _is_int(limit) and limit > 0 else None,
                "review_status": _text(value.get("review_status"), 60),
                "findings": summarise_findings(value.get("findings")),
                "findings_open": findings_open(value.get("findings"))}
    return None


def _line(lines: list[str], *prefixes: str) -> str:
    for line in lines:
        if line.startswith(prefixes):
            return _text(line, 300)
    return ""


def _gate_line(lines: list[str]) -> str:
    """The first line starting with `GATE ` or `Gate:`, whole, also when the pipeline set it as code. Only the
    text shown is cut to its display length: parse_gate reads the whole line, whose values a cut would lose."""
    for line in lines:
        line = line.strip()
        if len(line) > 1 and line.startswith("`") and line.endswith("`"):
            line = line[1:-1].strip()
        if line.startswith(("GATE ", "Gate:")):
            return " ".join(line.split())
    return ""


def _fraction(value) -> float | None:
    """A utilization or limit as a fraction of the allowance; anything else, a bool included, is None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 10:
        return round(float(value), 4)
    return None


def parse_gate(text: str) -> dict:
    """The fields of a GATE line, as far as it states them; None or '' for the rest.

    The cloud pipeline writes `GATE {"five_hour": …, "seven_day": …} line L limit C stage S reset T
    reported R`, or `GATE unknown: {JSON}` when its usage answer had another shape; older comments
    wrote `Gate: five_hour 0.05, seven_day 0.07 (max 0.07).`, whose max is the higher utilization,
    not a cap. limit is the cap a run compares the seven-day utilization with."""
    gate = {"seven_day": None, "five_hour": None, "line": None, "limit": None, "reset": None, "stage": "",
            "reported": "", "unknown": False}
    match = re.match(r"(?:GATE\b|Gate:)\s*(unknown:)?\s*(.*)$", text or "", re.S)
    if not match:
        return gate
    gate["unknown"] = bool(match.group(1))
    rest = match.group(2)
    if rest.startswith("{"):
        try:
            value, end = json.JSONDecoder().raw_decode(rest)
        except (ValueError, RecursionError):
            value, end = None, 0
        if isinstance(value, dict):
            for key in ("seven_day", "five_hour"):
                part = value.get(key)
                if isinstance(part, dict):
                    resets = part.get("resetsAt")
                    if key == "seven_day" and _is_int(resets) and 0 < resets < 10 ** 11:
                        gate["reset"] = dt.datetime.fromtimestamp(resets, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                    part = part.get("utilization")
                gate[key] = _fraction(part)
            rest = rest[end:]
    for key, word in re.findall(r"\b(line|limit|stage|reset|reported)\s+(\S+)", rest):
        if key in ("line", "limit"):
            try:
                gate[key] = _fraction(float(word))
            except ValueError:
                pass
        elif key == "reset" and RESET_TIME.fullmatch(word):
            gate["reset"] = word
        elif key in ("stage", "reported") and re.fullmatch(r"[a-z_]{1,24}", word):
            gate[key] = word
    # The older words: `five_hour 0.05, seven_day 0.07`.
    for key in ("seven_day", "five_hour"):
        if gate[key] is None:
            found = re.search(rf"\b{key}\s*[:=]?\s*(\d+(?:\.\d+)?)\b", rest)
            gate[key] = _fraction(float(found.group(1))) if found else None
    return gate


def comment_notice(lines: list[str]) -> str:
    """What the first line after the marker (and after a state or selection line) says about the stack:
    'held' when a stack update could not be merged, 'conflict' when its bold lead, or its first
    sentence without one, names a conflict; '' otherwise."""
    lead = next((line.strip() for line in lines[1:] if line.strip() and not line.startswith(STATE_PREFIX)
                 and line.strip() != SELECTION_MARKER), "")
    if STACK_HELD.match(lead):
        return "held"
    bold = re.match(r"\*\*(.+?)\*\*", lead)
    first = bold.group(1) if bold else re.split(r"(?<=[.!?])\s", lead, maxsplit=1)[0]
    return "conflict" if re.search(r"\bconflict", first, re.IGNORECASE) else ""


def _selection_table(lines: list[str]) -> list[list[str]]:
    rows = []
    for line in lines:
        line = line.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [_text(cell.strip().replace("**", ""), 120) for cell in line[1:-1].split("|")][:8]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells if cell):
            continue
        rows.append(cells)
        if len(rows) >= 7:
            break
    return rows


def classify_comment(comment: dict, repo: str) -> dict:
    """One trusted pipeline comment, reduced to what the page shows; no author and no free text."""
    body = (comment.get("body") or "").replace("\r\n", "\n")
    lines = body.split("\n")
    second = lines[1].strip() if len(lines) > 1 else ""
    state = parse_state(body)
    kind = "selection" if second == SELECTION_MARKER else "state" if state is not None else "note"
    headline = ""
    if second.startswith("**") and "·" in second:
        headline = _text(second.rsplit("·", 1)[1].strip(" *"), 80)
    branch = re.search(r"^Branch: `([^`]+)`(?:\s*·\s*head `([0-9a-f]{7,40})`)?", body, re.MULTILINE)
    record = {
        "id": comment.get("id"), "kind": kind, "number": _number_from_url(comment.get("issue_url")),
        "url": _url(comment.get("html_url"), repo), "created_at": comment.get("created_at"),
        "updated_at": comment.get("updated_at") or comment.get("created_at"), "headline": headline,
        "gate": _text(_gate_line(lines), 300), "kit": _line(lines, "kit:"),
        "branch": _text(branch.group(1), 120) if branch else "", "head": branch.group(2) if branch and branch.group(2) else "",
        "notice": comment_notice(lines),
    }
    if kind == "state":
        record["state"] = state
    if kind == "selection":
        record["table"] = _selection_table(lines[2:])
    return record


def _local_refs(pattern: re.Pattern, body: str, repo: str) -> set[int]:
    """Issue numbers the pattern names in this repository: unqualified, or qualified with repo itself."""
    return {int(number) for qualifier, number in pattern.findall(body)
            if not qualifier or qualifier.lower() == repo.lower()}


def link_pulls(pulls: list[dict], repo: str) -> dict[int, list[dict]]:
    """For each issue number, the pull requests that close it (keyword or branch) or are part of it.

    A reference qualified with another repository (`Closes other/project#640`) names that repository's
    issue, so it never links this repository's issue of the same number. A `claude/issue-N` branch
    closes its issue unless the body says it does not: `Part of #N` or `Refs #N` without a closing
    keyword for N makes it a part, as an issue branch often carries one slice of the issue."""
    links: dict[int, dict[int, str]] = {}
    for pull in pulls:
        number = pull["number"]
        body = pull.get("body") or ""
        closing = _local_refs(CLOSING, body, repo)
        partial = _local_refs(NOT_CLOSING, body, repo) - closing
        branch = BRANCH.match(((pull.get("head") or {}).get("ref")) or "")
        if branch and int(branch.group(1)) not in partial:
            closing.add(int(branch.group(1)))
        for issue in closing:
            links.setdefault(issue, {})[number] = "closes"
        for issue in _local_refs(PART_OF, body, repo) - closing:
            links.setdefault(issue, {}).setdefault(number, "part_of")
        if branch and int(branch.group(1)) in partial:
            links.setdefault(int(branch.group(1)), {}).setdefault(number, "part_of")
    return {issue: [{"pr": pr, "kind": kind} for pr, kind in sorted(found.items())] for issue, found in links.items()}


# Branches that are never the base of a stack: a merge of main back into dev has the head main, and
# a promotion into main would otherwise count as stacked on it.
UNSTACKED_BRANCHES = frozenset({"dev", "main"})


def pulls_toward_dev(pulls: list[dict], repo: str) -> dict[int, int | None]:
    """The open pull requests that reach dev, each with the number of the one it is stacked on, or None.

    One into dev reaches it. One whose base is the head branch of another that reaches dev, a branch
    of this repository, is stacked on that one, as the autodev runner stacks a task on the previous
    one; GitHub retargets it to dev when the lower one merges and its branch is deleted. A pull request
    into any other branch, such as a promotion into main, is left out, and so is one whose base only
    shares its name with a fork's branch; dev and main are never a stack's base."""
    reach: dict[int, int | None] = {}
    heads: dict[str, int] = {}
    pending = [pull for pull in pulls if isinstance(pull.get("number"), int) and pull.get("state") == "open"]
    added = True
    while added:
        added = False
        for pull in pending:
            if pull["number"] in reach:
                continue
            target = (pull.get("base") or {}).get("ref")
            if target == "dev":
                below = None
            elif isinstance(target, str) and target in heads:
                below = heads[target]
            else:
                continue
            reach[pull["number"]] = below
            head = pull.get("head") or {}
            name = (head.get("repo") or {}).get("full_name")
            if (isinstance(name, str) and name.lower() == repo.lower() and isinstance(head.get("ref"), str)
                    and head["ref"] not in UNSTACKED_BRANCHES):
                heads.setdefault(head["ref"], pull["number"])
            added = True
    return reach


def pull_state(pull: dict) -> str:
    if pull.get("merged_at"):
        return "merged"
    return "open" if pull.get("state") == "open" else "closed"


def derive_stage(issue: dict, links: list[dict]) -> tuple[str, dict]:
    """The first rule that matches decides. issue: state, state_reason, labels; links: pull requests.

    A link is {"number", "kind": "closes" | "part_of", "state": "open" | "merged" | "closed",
    "draft", "owner_review": the reason when it waits for the owner (its pipeline says the review is
    complete, or holds it for the owner's decision), else "", "owner_review_url": the comment that
    says so, or None, "stacked_on": the open pull request it is stacked on, or None, "merge_reasons":
    what stops its merge (merge_view), [] when nothing does}. Rule 4 names that comment as the rule's
    url. It gives waiting_for_owner only for a pull request whose merge nothing stops, and otherwise
    blocked, with those reasons as the rule's blocked.
    """
    labels = set(issue.get("labels") or [])

    def rule(index: int, text: str) -> tuple[str, dict]:
        number, name, stage = RULES[index - 1]
        return stage, {"n": number, "id": name, "text": text}

    if issue.get("state") == "closed":
        if issue.get("state_reason") == "not_planned":
            return rule(1, "closed as not planned")
        return rule(2, "closed" + (f" as {issue['state_reason']}" if issue.get("state_reason") else ""))
    merged = [link for link in links if link["state"] == "merged" and link["kind"] == "closes"]
    if merged:
        return rule(3, f"pull request #{merged[0]['number']}, which closes it, is merged into dev"
                       " (GitHub closes an issue by keyword only when a merge reaches main)")
    open_links = [link for link in links if link["state"] == "open"]
    # Each pull request the rule picks with what stops its merge, where a link that does not say is not known to
    # merge. One that nothing stops decides before the others.
    picked = [((["it is a draft"] if link.get("draft") else []) + link.get("merge_reasons", [MERGE_UNKNOWN]), link)
              for link in open_links if link.get("owner_review")]
    if picked:
        reasons, link = min(picked, key=lambda found: bool(found[0]))
        stage, decided = rule(4, f"pull request #{link['number']} is open and {link['owner_review']}"
                              + (f", but it is not ready to merge: {'; '.join(reasons)}" if reasons else ""))
        if link.get("owner_review_url"):
            decided["url"] = link["owner_review_url"]
        if reasons:
            stage, decided["blocked"] = "blocked", {"pull": link["number"], "reasons": reasons}
        return stage, decided
    ready = [link for link in open_links if not link.get("draft")]
    if ready:
        below = ready[0].get("stacked_on")
        return rule(5, f"pull request #{ready[0]['number']} is open for review"
                       + (f", stacked on #{below}" if below else ""))
    drafts = [link for link in open_links if link.get("draft")]
    if drafts:
        below = drafts[0].get("stacked_on")
        return rule(6, f"pull request #{drafts[0]['number']} is a draft" + (f", stacked on #{below}" if below else ""))
    if "autodev:in-progress" in labels:
        return rule(6, "label autodev:in-progress")
    if "autodev:blocked" in labels:
        return rule(7, "label autodev:blocked")
    if "autodev:next" in labels:
        return rule(8, "label autodev:next")
    if "autodev:ready" in labels:
        return rule(9, "label autodev:ready")
    return rule(10, issue.get("queued_reason") or "no linked pull request and no autodev stage label")


def same_head(recorded, current) -> bool:
    """A recorded head, full or abbreviated to at least seven characters, names the current head."""
    recorded, current = (recorded or "").lower(), (current or "").lower()
    return len(recorded) >= 7 and bool(re.fullmatch(r"[0-9a-f]{7,40}", recorded)) and current.startswith(recorded)


def owner_review(state: dict | None, note: dict | None, head: str | None) -> str:
    """Why a pull request waits for the owner, from its newest trusted pipeline comments, or ''.

    A completion counts only for the head it was recorded for: after a later push the head has not
    been reviewed, so a record of another head, or of none, never makes the issue wait for the owner."""
    if state is not None:
        info = state.get("state") or {}
        if (not info.get("unreadable") and info.get("review_status") in REVIEW_COMPLETE
                and same_head(info.get("head"), head)):
            return f"its autodev state for the current head says review_status {info['review_status']}"
        return ""
    if (note is not None and note.get("headline") == "waiting for the owner"
            and same_head(note.get("head"), head)):
        return "its newest autodev comment for the current head, which has no state block, says waiting for the owner"
    return ""


def round_limit(info: dict) -> tuple[int, str]:
    """The bot-round limit a state is held to, and the words that say which one it is: the max_bot_rounds
    the state names, a positive whole number, or else BOT_ROUND_LIMIT, the default the map assumes because
    the runner's configuration is private."""
    limit = info.get("max_bot_rounds")
    if _is_int(limit) and limit > 0:
        return limit, f"{limit} is the bot-round limit its state comment names"
    return BOT_ROUND_LIMIT, f"{BOT_ROUND_LIMIT} is the default bot-round limit the map assumes"


def owner_hold(state: dict | None, head: str | None) -> str:
    """Why a self-development pull request waits for the owner's decision, from its newest trusted state
    comment, or ''.

    review_status blocked counts for the head it was recorded for, like a completion: after a later push
    the gate resumes the pull request. Once rounds reached the bot-round limit (round_limit) the gate never
    resumes it, so there a blocked state holds it at any head, and so do findings left open while the review
    is not complete. The reason says whether the limit is the state's own or the default the map assumes."""
    if state is None:
        return ""
    info = state.get("state") or {}
    if info.get("unreadable"):
        return ""
    status, rounds = info.get("review_status"), info.get("rounds")
    limit, which = round_limit(info)
    at_limit = _is_int(rounds) and rounds >= limit
    if status == "blocked" and at_limit:
        return (f"its autodev state says review_status blocked at round {rounds}, and {which}: the pipeline holds "
                "it for your decision")
    if status == "blocked" and same_head(info.get("head"), head):
        return ("its autodev state for the current head says review_status blocked: the pipeline holds it for your "
                "decision")
    if at_limit and status not in REVIEW_COMPLETE and info.get("findings_open"):
        return (f"its autodev state is at round {rounds} with findings open and review_status {status or 'unset'}, "
                f"and {which}: the pipeline takes no further round, so it waits for your decision")
    return ""


def _account(item: dict) -> int | None:
    """The numeric id of the account that wrote a comment or opened a pull request; it is never published."""
    user = item.get("user")
    account = user.get("id") if isinstance(user, dict) else None
    return account if _is_int(account) else None


def pipeline_wrote(comment: dict, pull: dict) -> bool:
    """Whether the account that opened a self-development pull request wrote this comment on it, as its
    pipeline does: the pipeline opens the pull request and writes its state comments with one account.

    The autodev gate counts a state comment only when its run records name it, and ignores any other marked
    comment, however well formed (flows/autodev-gate.md). The records are private, so the map takes the
    pull request's author as the pipeline: a marked comment of another member never sets or lifts a hold."""
    author = _account(pull)
    return author is not None and _account(comment) == author


def issues_read(source: dict) -> dict[int, dict]:
    """Each issue read, by number, in its most recently updated copy; the issues endpoint lists pull
    requests too, and those are skipped."""
    seen: dict[int, dict] = {}
    for item in source["open_issues"] + source["closed_issues"]:
        if "pull_request" in item or not isinstance(item.get("number"), int):
            continue
        known = seen.get(item["number"])
        if known is None or (item.get("updated_at") or "") > (known.get("updated_at") or ""):
            seen[item["number"]] = item
    return seen


def is_unplaced(number: int, item: dict, mapped) -> bool:
    """An open issue that the roadmap does not place and that is not a close report: the Unplaced row.

    A close report records finished work; it is not a task the roadmap has to place. The issue's own
    record decides, not the bounded report list, which may not reach an old one; an issue that only
    carries the label and fails the checks stays visible here."""
    return number not in mapped and item.get("state") == "open" and close_report_title(item) is None


def self_development(pull: dict, repo: str) -> bool:
    """A self-development pull request: the label autodev and a claude/autodev-N branch of this
    repository itself (flows/autodev-gate.md)."""
    head = pull.get("head") or {}
    name = (head.get("repo") or {}).get("full_name")
    return ("autodev" in _labels(pull) and isinstance(name, str) and name.lower() == repo.lower()
            and isinstance(head.get("ref"), str) and bool(SELF_DEVELOPMENT_BRANCH.match(head["ref"])))


def own_branch(pull: dict, repo: str) -> bool:
    """The pull request comes from a branch of this repository, not from a fork or a deleted one."""
    name = ((pull.get("head") or {}).get("repo") or {}).get("full_name")
    return isinstance(name, str) and name.lower() == repo.lower()


def checked_pull_candidates(source: dict, repo: str) -> tuple[list[dict], int]:
    """The open pull requests toward dev whose checks, reviews and review comments the map reads: not
    drafts, from this repository's own branches, opened by a member (author association OWNER, MEMBER
    or COLLABORATOR), with a well-formed head; the self-development ones first, then those updated most
    recently, cut at CHECKED_PULLS; and how many the cut left out."""
    toward = pulls_toward_dev(source["open_pulls"], repo)
    found, seen = [], set()
    for pull in source["open_pulls"]:
        head = pull.get("head") or {}
        # The head is checked before it goes into a request path.
        if (not isinstance(pull.get("number"), int) or pull["number"] not in toward or pull["number"] in seen
                or pull.get("draft") or pull.get("author_association") not in TRUSTED_ASSOCIATIONS
                or not own_branch(pull, repo)
                or not isinstance(head.get("sha"), str) or not HEAD_SHA.fullmatch(head["sha"])):
            continue
        seen.add(pull["number"])
        found.append(pull)
    found.sort(key=lambda pull: (self_development(pull, repo), pull.get("updated_at") or "", pull["number"]),
               reverse=True)
    return found[:CHECKED_PULLS], max(0, len(found) - CHECKED_PULLS)


def ci_summary(check_runs) -> dict:
    """The check runs on a head (the answer of commits/{head}/check-runs) counted by outcome, and one
    word for them: unread, none, failing, pending, cancelled, other (neutral or unknown) or green."""
    counts = {"success": 0, "skipped": 0, "failed": 0, "cancelled": 0, "running": 0, "queued": 0, "other": 0}
    runs = check_runs.get("check_runs") if isinstance(check_runs, dict) else None
    if not isinstance(runs, list):
        return dict(counts, read=False, total=0, complete=False, state="unread")
    runs = [run for run in runs if isinstance(run, dict)]
    for run in runs:
        status, conclusion = run.get("status"), run.get("conclusion")
        if status == "in_progress":
            counts["running"] += 1
        elif status != "completed":
            counts["queued"] += 1
        elif conclusion in ("success", "skipped", "cancelled"):
            counts[conclusion] += 1
        elif conclusion in CHECK_FAILED:
            counts["failed"] += 1
        else:
            counts["other"] += 1
    total = check_runs.get("total_count")
    complete = not (_is_int(total) and total > len(runs))
    state = ("none" if not runs else "failing" if counts["failed"] else
             "pending" if counts["running"] or counts["queued"] else "cancelled" if counts["cancelled"] else
             "other" if counts["other"] else "green")
    return dict(counts, read=True, total=max(total, len(runs)) if _is_int(total) else len(runs), complete=complete,
                state=state)


def copilot_answers(head: str, reviews: list) -> list[str]:
    """The bodies of Copilot's reviews of the head, its refusals (COPILOT_REFUSAL) among them; without the empty
    COMMENTED reviews it leaves when it only replies in a thread."""
    return [review["body"] for review in reviews
            if isinstance(review, dict) and (review.get("user") or {}).get("login") == COPILOT_REVIEWER
            and bool(head) and review.get("commit_id") == head
            and isinstance(review.get("body"), str) and review["body"].strip()]


def bot_state(head: str, check_runs, reviews) -> dict:
    """Whether each trusted review bot finished on the head, or None when its answer was not read:
    CodeRabbit by its check run's success, Copilot by an answer on that head that is not a refusal."""
    runs = check_runs.get("check_runs") if isinstance(check_runs, dict) else None
    name, slug = CODERABBIT_CHECK
    coderabbit = None if not isinstance(runs, list) else any(
        isinstance(run, dict) and run.get("name") == name and (run.get("app") or {}).get("slug") == slug
        and run.get("conclusion") == "success" for run in runs)
    copilot = None if not isinstance(reviews, list) else any(
        not COPILOT_REFUSAL.match(body) for body in copilot_answers(head, reviews))
    return {"coderabbit": coderabbit, "copilot": copilot}


def thread_summary(answer) -> dict:
    """The review threads of a pull request from GitHub's answer to MERGE_QUERY: a thread is open until it is
    resolved, wherever its lines are now. complete: the answer held every thread."""
    threads = answer.get("reviewThreads") if isinstance(answer, dict) else None
    nodes = threads.get("nodes") if isinstance(threads, dict) else None
    if not isinstance(nodes, list):
        return {"read": False, "total": 0, "open": 0, "complete": False}
    read = [node for node in nodes if isinstance(node, dict)]
    total = threads.get("totalCount")
    total = max(total, len(nodes)) if _is_int(total) else len(nodes)
    return {"read": True, "total": total, "open": sum(1 for node in read if node.get("isResolved") is not True),
            "complete": total == len(read) and "reviewThreads" not in answer.get("unread", ())}


def head_checks(answer) -> dict:
    """The checks on a pull request's head from GitHub's answer to MERGE_QUERY: how many ran, the names of those
    that failed, how many still run, and complete, whether the answer held every one.

    A workflow that ran again on the same head leaves the checks of both runs, of which only the newer counts: of
    the checks of one name, app, workflow and event, the one started last, or not started yet. Without the
    workflow, which GitHub can refuse, a check of one name may be another workflow's, so every check counts."""
    rollup = answer.get("statusCheckRollup") if isinstance(answer, dict) else None
    contexts = rollup.get("contexts") if isinstance(rollup, dict) else None
    nodes = contexts.get("nodes") if isinstance(contexts, dict) else None
    complete = isinstance(answer, dict) and "statusCheckRollup" not in answer.get("unread", ())
    if not isinstance(nodes, list):
        # Null is GitHub's answer for a head on which nothing ran, unless it failed on the field.
        complete = complete and "statusCheckRollup" in answer and rollup is None
        return {"total": 0, "failed": [], "running": 0, "complete": complete}
    every = "workflowRun" in answer.get("unread", ())
    newest: dict[tuple, tuple[str, str, bool, bool]] = {}
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            complete = False
            continue
        if node.get("__typename") == "StatusContext":
            name, key = node.get("context"), ("status", node.get("context"))
            running, passed = node.get("state") in ("PENDING", "EXPECTED"), node.get("state") == "SUCCESS"
        else:
            suite = node.get("checkSuite") or {}
            run = suite.get("workflowRun") or {}
            name = node.get("name")
            key = (name, (suite.get("app") or {}).get("slug"), (run.get("workflow") or {}).get("name"), run.get("event"))
            running = node.get("status") != "COMPLETED"
            passed = str(node.get("conclusion")).lower() in CHECK_HARMLESS
        key = (*key, index) if every else key
        started = node.get("startedAt") or ("9" if running else "")
        if key not in newest or started >= newest[key][0]:
            newest[key] = (started, _text(MENTION.sub("", STEERING.sub("", str(name))), 80), running, passed)
    total = contexts.get("totalCount")
    failed = [name for _, name, running, passed in newest.values() if not running and not passed]
    return {"total": len(newest), "failed": list(dict.fromkeys(failed)),
            "running": sum(1 for _, _, running, _ in newest.values() if running),
            "complete": complete and not (_is_int(total) and total > len(nodes))}


def merge_view(answer, head, base, stacked_on: int | None = None) -> dict:
    """What stops the merge of an open pull request, in words, from GitHub's answer to MERGE_QUERY.

    head and base are the ones the map read it with. state is clean only when GitHub found no conflict with that
    base, every thread is resolved, no review asks for changes and every check on that head ended well. An approval
    that the base branch's rules ask for is no reason: it is the owner's to give or to pass over. It is blocked when something stops it,
    and unknown when nothing known does but GitHub had not said whether it merges, or answered for a pull request
    that had changed since the map read it. reasons names each."""
    changed = (MERGE_UNKNOWN if not isinstance(answer, dict)
               else "GitHub gave no answer for it" if answer.get("refused")
               else "closed or merged while the map read it" if answer.get("state") != "OPEN"
               else "pushed to while the map read it" if not head or answer.get("headRefOid") != head
               else "retargeted while the map read it" if answer.get("baseRefName") != base else "")
    if changed:
        return {"state": "unknown", "reasons": [changed], "threads": thread_summary(None)}
    threads, checks = thread_summary(answer), head_checks(answer)
    conflict = answer.get("mergeable") == "CONFLICTING"
    reasons = [f"conflicts with {f'#{stacked_on}' if stacked_on else _text(base, 120)}"] if conflict else []
    if threads["open"]:
        reasons.append(f"{threads['open']} thread{'' if threads['open'] == 1 else 's'} open")
    if checks["failed"]:
        more = len(checks["failed"]) - MERGE_NAMES
        reasons.append(f"checks failed: {', '.join(checks['failed'][:MERGE_NAMES])}"
                       + (f" and {more} more" if more > 0 else ""))
    if checks["running"]:
        reasons.append("checks running")
    if answer.get("reviewDecision") == "CHANGES_REQUESTED":
        reasons.append("a review asks for changes")
    if checks["complete"] and not checks["total"] and not conflict:
        # GitHub starts no pull request workflow for a head that conflicts, so there the conflict says it all.
        reasons.append("no check ran")
    unread = [] if conflict or answer.get("mergeable") == "MERGEABLE" else [MERGE_UNKNOWN]
    if not threads["complete"]:
        unread.append("not every thread was read")
    if "reviewDecision" in answer.get("unread", ()):
        unread.append("the review decision was not read")
    if not checks["complete"]:
        unread.append("not every check was read")
    return {"state": "blocked" if reasons else "unknown" if unread else "clean", "reasons": reasons + unread,
            "threads": threads}


def merge_ready(head: str, check_runs, reviews, merge: dict) -> tuple[bool, str]:
    """Whether a pull request's current head is ready to merge, and why or why not.

    check_runs: the answer of commits/{head}/check-runs; reviews: the pull request's reviews; merge: what
    merge_view says. At least one check ran and every one concluded success or skipped (a cancelled, neutral,
    queued or running one is not green); both trusted review bots finished on this head (bot_state); and
    nothing stops its merge: no conflict, no thread that is not resolved, and a state that GitHub gave."""
    runs = check_runs.get("check_runs") if isinstance(check_runs, dict) else None
    if not isinstance(runs, list):
        return False, "its check runs were not read"
    runs = [run for run in runs if isinstance(run, dict)]
    if not runs:
        return False, "no check ran on its head"
    total = check_runs.get("total_count")
    if _is_int(total) and total > len(runs):
        return False, f"its head has {total} check runs, more than the page read"
    for run in runs:
        if run.get("status") != "completed":
            return False, f"check {_text(run.get('name'), 80)} is {_text(run.get('status'), 30)}"
        if run.get("conclusion") not in CHECK_PASSED:
            return False, f"check {_text(run.get('name'), 80)} concluded {_text(run.get('conclusion'), 30)}"
    bots = bot_state(head, check_runs, reviews)
    if not bots["coderabbit"]:
        return False, "CodeRabbit's check run did not succeed on its head"
    if bots["copilot"] is None:
        return False, "its reviews were not read"
    if not bots["copilot"]:
        # Whatever Copilot answered on a head it has not reviewed is a refusal.
        return False, ("Copilot answered that it was unable to review its head" if copilot_answers(head, reviews)
                       else "Copilot has not reviewed its head with a body")
    if merge["state"] != "clean":
        return False, "; ".join(merge["reasons"])
    return True, (f"every check passed or was skipped, both review bots finished on head {head[:7]}, every review "
                  "thread is resolved, and GitHub finds no conflict")


def stack_order(numbers, below: dict) -> list[tuple[int, int]]:
    """Pull requests from dev upward, each with its depth: every one stacked on none of them (into dev,
    or on a pull request outside them) starts a chain, and the ones stacked on it follow depth first,
    lower numbers first."""
    above: dict = {}
    for number in numbers:
        parent = below.get(number)
        above.setdefault(parent if parent in numbers else None, []).append(number)
    order: list[tuple[int, int]] = []

    def walk(parent, depth):
        for number in sorted(above.get(parent, [])):
            order.append((number, depth))
            walk(number, depth + 1)

    walk(None, 0)
    return order


def _newest(records):
    return max(records, key=lambda record: record.get("updated_at") or "", default=None)


def pipeline_step(latest: dict | None, close_report: dict | None) -> dict:
    """The step of the newest public pipeline event, Gate to Close report."""
    if close_report and (latest is None or (close_report.get("created_at") or "") > (latest.get("updated_at") or "")):
        return {"step": "close_report", "why": f"close report #{close_report['number']} is the newest event"}
    if latest is None:
        return {"step": None, "why": "no trusted pipeline comment in the window read"}
    where = f"#{latest['number']}" if latest.get("number") else "a comment"
    if latest["kind"] == "selection":
        return {"step": "selection", "why": f"the newest event is a selection on {where}"}
    if latest["kind"] == "state":
        info = latest.get("state") or {}
        if not info.get("unreadable") and info.get("review_status") in REVIEW_COMPLETE:
            return {"step": "state", "why": f"the state on {where} says the review is complete"}
        return {"step": "review", "why": f"the state on {where} says review_status {info.get('review_status') or 'unreadable'}"}
    headline = latest.get("headline") or ""
    steps = {"started": "implementation", "review pending": "review", "waiting for the owner": "state"}
    if headline in steps:
        return {"step": steps[headline], "why": f"the newest comment, on {where}, says {headline}"}
    if "gate" in headline or "wait" in headline:
        return {"step": "gate", "why": f"the newest comment, on {where}, says {headline}"}
    return {"step": None, "why": f"the newest comment, on {where}, names no step"}


# --- review rounds --------------------------------------------------------------------------------

def review_bot(user) -> str:
    """'coderabbit', 'copilot' or 'gemini' for the account of a trusted review bot, matched by its numeric id; ''
    for any other account."""
    if not isinstance(user, dict) or not _is_int(user.get("id")):
        return ""
    return REVIEW_BOTS.get(user["id"], "")


def severity_band(label) -> str:
    """A bot's severity word in one of SEVERITIES."""
    return SEVERITY_BANDS.get(str(label or "").lower(), "unrated")


def coderabbit_severity(body) -> str:
    """The label of a CodeRabbit inline finding, from the first line after its marker comments, such as
    `**<picture>…</picture> Minor** · **Functional Correctness**` or `_⚠️ Potential issue_ | _🟠 Major_`."""
    for line in str(body or "").replace("\r\n", "\n").split("\n")[:12]:
        plain = re.sub(r"<!--.*?-->|<[^>]*>", "", line).strip()
        if plain:
            found = CODERABBIT_LABEL.search(plain)
            return found.group(1).lower() if found else ""
    return ""


def coderabbit_body_findings(body) -> list[tuple[str, str]]:
    """The findings a CodeRabbit review states only in its body, as (label, file or ''): each item of a
    severity group that names its file or is an architecture note, and each architecture note that carries
    its own severity. A note without one that follows an inline finding's link in its item, or one the body
    says is also flagged inline, belongs to an inline finding, which its thread counts."""
    found, group = [], ""
    for match in CODERABBIT_BODY.finditer(str(body or "")):
        if match.group("group") is not None:
            group = match.group("group").lower()
        elif match.group("path") is not None:
            found.append((group, match.group("path").strip()))
        elif match.group("inline") is None:
            badge = CODERABBIT_BADGE.search(match.group("row"))
            if badge or match.group("item"):
                found.append((badge.group(1).lower() if badge else group, ""))
        if len(found) >= 200:
            break
    return found


def copilot_severities(body) -> dict[int, str]:
    """The severity Copilot's review body gives each finding it lists, by the id of the finding's thread."""
    return {int(number): level.lower() for level, number in COPILOT_ITEM.findall(str(body or ""))}


def review_rounds(reviews, comments) -> list[dict] | None:
    """The review rounds of a pull request, oldest first, or None when its reviews were not read.

    A round is a head that a trusted review bot reviewed: a review of that head with a body, or a finding
    on it. Copilot's answer that it could not review the head is no review.

    A finding is a thread the bot started (a review comment that replies to none), in the round of
    the review it belongs to, else of the commit it was made on, with its file and the severity the bot
    gave it: CodeRabbit's label in the comment, Copilot's in its review body. A finding CodeRabbit states
    only in its review body counts too, with its file when it names one. Each round has every file its
    findings name, by the path as they name it, the most findings first: repeated_path reads them all, and
    rounds_view cuts the list that data.json shows to ROUND_FILES and shortens the paths it shows."""
    if not isinstance(reviews, list):
        return None
    heads: dict[int, str] = {}
    found: dict[str, dict] = {}
    copilot: dict[int, str] = {}

    def round_of(head: str, at, bot: str) -> dict:
        entry = found.setdefault(head, {"at": "", "bots": set(), "findings": {key: 0 for key in SEVERITIES},
                                        "files": {}})
        at = at if isinstance(at, str) else ""
        if at and (not entry["at"] or at < entry["at"]):
            entry["at"] = at
        entry["bots"].add(bot)
        return entry

    def add(entry: dict, label, path) -> None:
        entry["findings"][severity_band(label)] += 1
        if isinstance(path, str) and path.strip():
            entry["files"][path] = entry["files"].get(path, 0) + 1

    for review in reviews:
        if not isinstance(review, dict):
            continue
        bot, head = review_bot(review.get("user")), review.get("commit_id")
        if not bot or not isinstance(head, str) or not HEAD_SHA.fullmatch(head):
            continue
        if _is_int(review.get("id")):
            heads[review["id"]] = head
        body = review.get("body") if isinstance(review.get("body"), str) else ""
        if bot == "copilot":
            copilot.update(copilot_severities(body))
        if body.strip() and not (bot == "copilot" and COPILOT_REFUSAL.match(body)):
            entry = round_of(head, review.get("submitted_at"), bot)
            if bot == "coderabbit":
                for label, path in coderabbit_body_findings(body):
                    add(entry, label, path)
    for comment in comments if isinstance(comments, list) else []:
        if not isinstance(comment, dict) or comment.get("in_reply_to_id") is not None:
            continue
        bot, identifier = review_bot(comment.get("user")), comment.get("id")
        review = comment.get("pull_request_review_id")
        head = (heads.get(review) if _is_int(review) else None) or comment.get("original_commit_id")
        if not bot or not isinstance(head, str) or not HEAD_SHA.fullmatch(head):
            continue
        label = (coderabbit_severity(comment.get("body")) if bot == "coderabbit"
                 else copilot.get(identifier, "") if _is_int(identifier) else "")
        add(round_of(head, comment.get("created_at"), bot), label, comment.get("path"))
    ordered = sorted(found.items(), key=lambda item: (item[1]["at"], item[0]))
    return [{"n": index + 1, "head": head, "at": entry["at"] or None, "bots": sorted(entry["bots"]),
             "findings": entry["findings"], "total": sum(entry["findings"].values()),
             "files": dict(sorted(entry["files"].items(), key=lambda item: (-item[1], item[0])))}
            for index, (head, entry) in enumerate(ordered)]


def _shown_files(files: dict) -> dict:
    """The ROUND_FILES files of a round with the most findings as data.json shows them: each path shortened to
    PATH_SHOWN, with the findings of the paths that read alike once shortened added up."""
    shown: dict[str, int] = {}
    for path, count in list(files.items())[:ROUND_FILES]:
        name = _text(path, PATH_SHOWN)
        shown[name] = shown.get(name, 0) + count
    return shown


def _folder(path: str) -> str:
    """A file's own folder with a trailing slash, or '' for a file at the repository's root."""
    return path.rsplit("/", 1)[0] + "/" if "/" in path else ""


def repeated_path(rounds: list[dict], run: int = REPEAT_ROUNDS) -> dict | None:
    """The file, else the folder, that holds findings in `run` or more rounds in a row, or None.

    A file is named before a folder; among several, the longest run wins, then the one with more findings
    in it, then the first in path order. A folder is a file's own folder, never the repository's root."""
    for kind in ("file", "directory"):
        counts = []
        for entry in rounds:
            files = entry.get("files") or {}
            if kind == "file":
                counts.append(dict(files))
            else:
                folders: dict[str, int] = {}
                for path, count in files.items():
                    if _folder(path):
                        folders[_folder(path)] = folders.get(_folder(path), 0) + count
                counts.append(folders)
        best = None
        for path in sorted({path for found in counts for path in found}):
            length = 0
            for index, found in enumerate(counts):
                length = length + 1 if path in found else 0
                if length >= run:
                    total = sum(counts[step][path] for step in range(index - length + 1, index + 1))
                    if best is None or (length, total) > (best[0], best[1]):
                        best = (length, total, path, index)
        if best:
            length, total, path, end = best
            return {"path": path, "kind": kind, "rounds": length, "findings": total,
                    "first": rounds[end - length + 1]["n"], "last": rounds[end]["n"]}
    return None


# --- changes --------------------------------------------------------------------------------------

def _moment(value) -> dt.datetime | None:
    """A GitHub time as an aware UTC datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(dt.timezone.utc) if moment.tzinfo else None


def risk_issue(item: dict) -> bool:
    """An issue labelled autodev:risk by a member of the repository."""
    return ("autodev:risk" in _labels(item) and item.get("author_association") in TRUSTED_ASSOCIATIONS
            and "pull_request" not in item)


def decision_text(comment: dict) -> str | None:
    """The first line of a member's comment that records a decision, or None: its first line opens with a
    phrase of DECISION once Markdown marks are set aside, so a pipeline comment, whose first line is the
    marker, never does. Mentions are dropped, so no account name reaches the page."""
    body = (comment.get("body") or "").replace("\r\n", "\n")
    if comment.get("author_association") not in TRUSTED_ASSOCIATIONS:
        return None
    first = next((line for line in body.split("\n") if line.strip()), "")
    plain = re.sub(r"^[\s>#*_~`-]+", "", first)
    if not DECISION.match(plain):
        return None
    return _text(MENTION.sub("", plain.replace("**", "").replace("__", "")), 200)


def change_feed(source: dict, repo: str, now: dt.datetime, pipeline: list[tuple[dict, dict]]) -> dict:
    """What changed in the CHANGE_DAYS before the build, newest first: pull requests toward dev opened, and
    those merged into dev or main; issues opened (a close report and a risk issue as their own kinds) and
    closed; self-development pull requests whose pipeline's state comment turned to a new review status, and
    as unverified reports any other trusted state comment that did; and members' comments that record a
    decision. pipeline: each trusted pipeline comment as classify_comment gives it, with the comment it was
    read from."""
    start, end = now - dt.timedelta(days=CHANGE_DAYS), now
    feed: list[dict] = []
    titles: dict[int, str] = {}

    def within(moment) -> bool:
        return moment is not None and start <= moment <= end

    toward = pulls_toward_dev(source["open_pulls"], repo)
    pulls: dict[int, dict] = {}
    for pull in source["open_pulls"] + source["closed_pulls"] + source["main_pulls"]:
        number = pull.get("number")
        target = (pull.get("base") or {}).get("ref")
        reaches = number in toward if pull.get("state") == "open" else target in ("dev", "main")
        if not _is_int(number) or not reaches:
            continue
        known = pulls.get(number)
        if known is None or (pull.get("updated_at") or "") > (known.get("updated_at") or ""):
            pulls[number] = pull
    for number, pull in sorted(pulls.items()):
        target = (pull.get("base") or {}).get("ref")
        common = {"number": number, "title": _text(pull.get("title"), 160), "url": _url(pull.get("html_url"), repo),
                  "pull": True, "base": _text(target, 120), "self_development": self_development(pull, repo)}
        titles[number] = common["title"]
        opened, merged = _moment(pull.get("created_at")), _moment(pull.get("merged_at"))
        if target != "main" and within(opened):
            feed.append(dict(common, kind="pull_opened", at=_iso(opened), draft=bool(pull.get("draft"))))
        if within(merged):
            feed.append(dict(common, kind="pull_merged", at=_iso(merged)))

    issues: dict[int, dict] = {}
    for item in source["open_issues"] + source["closed_issues"] + source["close_reports"] + source["risks"]:
        if "pull_request" in item or not _is_int(item.get("number")):
            continue
        known = issues.get(item["number"])
        if known is None or (item.get("updated_at") or "") > (known.get("updated_at") or ""):
            issues[item["number"]] = item
    for number, item in sorted(issues.items()):
        common = {"number": number, "title": _text(item.get("title"), 200), "url": _url(item.get("html_url"), repo),
                  "pull": False}
        titles.setdefault(number, common["title"])
        opened, closed = _moment(item.get("created_at")), _moment(item.get("closed_at"))
        if within(opened):
            report = close_report_title(item)
            if report:
                feed.append(dict(common, kind="close_report", at=_iso(opened), issue=int(report.group(1)),
                                 title=_text(report.group(2), 160)))
            elif risk_issue(item):
                named = sorted(set(_numbers(f"{item.get('title') or ''}\n{item.get('body') or ''}")) - {number})
                feed.append(dict(common, kind="risk", at=_iso(opened), issues=named[:20]))
            else:
                feed.append(dict(common, kind="issue_opened", at=_iso(opened)))
        if item.get("state") == "closed" and within(closed):
            feed.append(dict(common, kind="issue_closed", at=_iso(closed), reason=_text(item.get("state_reason"), 30)))

    def on_pull(url, number) -> bool:
        # Whether a comment is on a pull request: one of those above, or any other that the comment's own link
        # names, as GitHub links a comment on a pull request under /pull/ and one on an issue under /issues/.
        return number in pulls or (_is_int(number) and isinstance(url, str)
                                   and url.startswith(f"https://github.com/{repo}/pull/{number}#"))

    # A state comment turns a pull request to a new review status when the one before it on the same pull
    # request, among those read from the same source, said another; the first one read counts as a turn. A
    # pipeline change is a turn of the state comments its pipeline wrote on a self-development pull request read
    # here: the account that opened it, the only one rule 4 reads there (pipeline_wrote). Any other trusted state
    # comment, another member's there or one on any other pull request or issue, cannot be tied to the pipeline,
    # whose gate counts only what its run records name, so its turns are unverified reports.
    states: dict[tuple[int, bool], list[dict]] = {}
    for event, comment in pipeline:
        readable = not (event.get("state") or {}).get("unreadable")
        if event["kind"] == "state" and event["number"] is not None and readable:
            pull = pulls.get(event["number"])
            own = pull is not None and self_development(pull, repo) and pipeline_wrote(comment, pull)
            states.setdefault((event["number"], own), []).append(event)
    for (number, own), found in sorted(states.items()):
        before = None
        for event in sorted(found, key=lambda event: (event.get("updated_at") or "", event.get("id") or 0)):
            status, written = event["state"].get("review_status") or "", _moment(event.get("updated_at"))
            if status != before and status in PIPELINE_STATUSES and within(written):
                feed.append({"kind": "pipeline" if own else "state_report", "at": _iso(written), "number": number,
                             "title": titles.get(number, ""), "url": event["url"],
                             "pull": on_pull(event["url"], number), "status": status, "from": before or None,
                             "rounds": event["state"].get("rounds")})
            before = status

    for comment in source["comments"]:
        text = decision_text(comment)
        made = _moment(comment.get("created_at"))
        if text is None or not within(made):
            continue
        number, url = _number_from_url(comment.get("issue_url")), _url(comment.get("html_url"), repo)
        feed.append({"kind": "decision", "at": _iso(made), "number": number, "title": titles.get(number, ""),
                     "url": url, "pull": on_pull(url, number), "text": text})

    order = {kind: index for index, kind in enumerate(CHANGE_KINDS)}
    feed.sort(key=lambda event: (event["at"], -order[event["kind"]], event.get("number") or 0), reverse=True)
    counts = {kind: sum(1 for event in feed if event["kind"] == kind) for kind in CHANGE_KINDS}
    return {"days": CHANGE_DAYS, "windows": list(CHANGE_WINDOWS), "since": _iso(start), "until": _iso(end),
            "counts": counts, "events": feed[:CHANGE_LIMIT], "cut": len(feed) > CHANGE_LIMIT}


def build_data(roadmap: dict, source: dict, repo: str, now: dt.datetime, mode: str) -> dict:
    """data.json: the roadmap with each mapped issue's stage, the unplaced issues and the autodev view."""
    places = issue_places(roadmap)
    lead_titles = {lead["number"]: lead["title"] for wave in roadmap["waves"] for lead in wave["lead"]}
    notes = list(roadmap["notes"])

    issues_seen = issues_read(source)
    open_items = source["open_issues"]

    since = pulls_since(roadmap["snapshot"])
    toward_dev = pulls_toward_dev(source["open_pulls"], repo)
    pulls: dict[int, dict] = {}
    for pull in source["open_pulls"] + source["closed_pulls"]:
        if pull.get("state") == "open":
            if pull.get("number") not in toward_dev:
                continue
        elif ((pull.get("base") or {}).get("ref")) != "dev" or (pull.get("closed_at") or "") < since:
            continue
        pulls[pull["number"]] = pull

    promotion = None
    for pull in source["promotions"]:
        if is_promotion(pull, repo) and (promotion is None or pull["merged_at"] > promotion["merged_at"]):
            promotion = {"number": pull["number"], "url": _url(pull.get("html_url"), repo),
                         "merged_at": pull["merged_at"], "title": _text(pull.get("title"), 120)}

    # Each trusted pipeline comment as the page shows it, with the comment it was read from, whose author and
    # whole GATE line the page never gets.
    pipeline = [(classify_comment(comment, repo), comment) for comment in source["comments"] if trusted(comment)]
    events = [event for event, _ in pipeline]
    by_number: dict[int, dict[str, list]] = {}
    for event, comment in pipeline:
        if event["number"] is not None:
            by_number.setdefault(event["number"], {}).setdefault(event["kind"], []).append((event, comment))

    pull_records: dict[int, dict] = {}
    for number, pull in pulls.items():
        kinds = by_number.get(number, {})
        is_self = self_development(pull, repo)
        # A self-development pull request's state is the newest one its pipeline wrote (pipeline_wrote).
        state = _newest([event for event, comment in kinds.get("state", [])
                         if not is_self or pipeline_wrote(comment, pull)])
        note = _newest([event for event, _ in kinds.get("note", []) if event.get("headline")])
        newest = _newest([event for found in kinds.values() for event, _ in found])
        state_view = None
        if state is not None:
            state_view = dict(state["state"], url=state["url"], when=state["updated_at"], gate=state["gate"],
                              kit=state["kit"])
        merged_at = pull.get("merged_at")
        is_open = pull.get("state") == "open"
        stacked_on = toward_dev.get(number) if is_open else None
        head = (pull.get("head") or {}).get("sha")
        # A decision the pipeline left to the owner holds a stacked pull request too; a completed review
        # does not, since a stacked pull request waits for the one below it, not for the owner's merge.
        hold = owner_hold(state, head) if is_self and is_open else ""
        review = "" if hold or stacked_on else owner_review(state, note, head)
        said_by = state if hold or (review and state is not None) else note if review else None
        pull_records[number] = {
            "number": number, "title": _text(pull.get("title"), 160), "url": _url(pull.get("html_url"), repo),
            "state": pull_state(pull), "draft": bool(pull.get("draft")), "merged_at": merged_at,
            "released": bool(merged_at and promotion and merged_at < promotion["merged_at"]),
            "branch": _text(((pull.get("head") or {}).get("ref")), 120), "autodev": state_view,
            "owner_review": hold or review, "owner_review_url": said_by["url"] if said_by else None,
            "hold": bool(hold), "self_development": is_self,
            "stacked_on": stacked_on,
            "merge": merge_view(source["merge_states"].get(str(number)), head, (pull.get("base") or {}).get("ref"),
                                stacked_on) if is_open else None,
            "headline": note["headline"] if note else "",
            # What the newest trusted pipeline comment on it says about the stack, with that comment.
            "notice": ({"kind": newest["notice"], "url": newest["url"], "when": newest["updated_at"]}
                       if is_open and newest and newest.get("notice") else None),
        }

    links = link_pulls(list(pulls.values()), repo)
    reports = []
    for item in source["close_reports"]:
        match = close_report_title(item)
        if match is None:
            continue
        reports.append({"number": item["number"], "issue": int(match.group(1)), "title": _text(match.group(2), 160),
                        "url": _url(item.get("html_url"), repo), "state": item.get("state"),
                        "created_at": item.get("created_at")})
    reports.sort(key=lambda report: report["created_at"] or "", reverse=True)
    report_for = {}
    for report in reports:
        report_for.setdefault(report["issue"], report)

    risks = []
    for item in source["risks"]:
        if (item.get("state") != "open" or "autodev:risk" not in _labels(item)
                or item.get("author_association") not in TRUSTED_ASSOCIATIONS or "pull_request" in item):
            continue
        named = sorted(set(_numbers(f"{item.get('title') or ''}\n{item.get('body') or ''}")) - {item["number"]})
        risks.append({"number": item["number"], "title": _text(item.get("title"), 160),
                      "url": _url(item.get("html_url"), repo), "issues": named[:20],
                      "created_at": item.get("created_at")})
    risks_for: dict[int, list] = {}
    for risk in risks:
        for number in risk["issues"]:
            risks_for.setdefault(number, []).append({"number": risk["number"], "title": risk["title"],
                                                      "url": risk["url"]})

    def record(number: int, item: dict | None) -> dict:
        place = places.get(number, {})
        if item is None:
            issue = {"state": "open", "state_reason": None, "labels": [], "queued_reason":
                     "not in the GitHub reads, so shown as open and queued" if source["complete"]
                     else "not in the offline fixture, so shown as open and queued"}
        else:
            issue = {"state": item.get("state"), "state_reason": item.get("state_reason"), "labels": _labels(item)}
        issue_links = []
        for link in links.get(number, []):
            pull = pull_records[link["pr"]]
            issue_links.append({"number": pull["number"], "kind": link["kind"], "state": pull["state"],
                                "draft": pull["draft"], "owner_review": pull["owner_review"],
                                "owner_review_url": pull["owner_review_url"], "stacked_on": pull["stacked_on"],
                                "merge_reasons": pull["merge"]["reasons"] if pull["merge"] else []})
        stage, rule = derive_stage(issue, issue_links)
        title = item.get("title") if item else lead_titles.get(number, f"Issue #{number}")
        return {
            "number": number, "title": _text(title, 200),
            "url": _url(item.get("html_url"), repo) if item else f"https://github.com/{repo}/issues/{number}",
            "state": issue["state"], "state_reason": issue["state_reason"], "seen": item is not None,
            "labels": issue["labels"][:12], "created_at": item.get("created_at") if item else None,
            "closed_at": item.get("closed_at") if item else None, "wave": place.get("wave"),
            "theme": place.get("theme"), "lead": place.get("lead", False), "stage": stage, "rule": rule,
            "prs": [dict(pull_records[link["pr"]], link=link["kind"]) for link in links.get(number, [])],
            "close_report": report_for.get(number), "risks": risks_for.get(number, []),
        }

    issues = {}
    for number in places:
        issues[str(number)] = record(number, issues_seen.get(number))
    missing = sorted(int(number) for number, issue in issues.items() if not issue["seen"])
    if missing and source["complete"]:
        notes.append(f"{len(missing)} mapped issues were not in the GitHub reads and are shown as queued.")

    unplaced = []
    for number, item in sorted(issues_seen.items()):
        if not is_unplaced(number, item, places):
            continue
        entry = record(number, item)
        entry["wave"] = "unplaced"
        entry["before_snapshot"] = (item.get("created_at") or "") < since
        unplaced.append(entry)

    waves = []
    for wave in roadmap["waves"]:
        counts = {stage: 0 for stage in STAGES}
        for number in wave["issues"]:
            counts[issues[str(number)]["stage"]] += 1
        waves.append(dict(wave, counts=counts, remainder=not wave["issues"]))
    totals = {stage: 0 for stage in STAGES}
    for issue in issues.values():
        totals[issue["stage"]] += 1
    unplaced_counts = {stage: 0 for stage in STAGES}
    for issue in unplaced:
        unplaced_counts[issue["stage"]] += 1

    # The open pull requests toward dev, each with its checks, bots and threads when they were read.
    candidates, unchecked = checked_pull_candidates(source, repo)
    checked = {pull["number"] for pull in candidates}
    if unchecked:
        notes.append(f"The map reads the check runs and reviews of only {CHECKED_PULLS} open pull requests "
                     f"toward dev, the self-development ones first, then the most recently updated; {unchecked} "
                     f"more {'was' if unchecked == 1 else 'were'} not checked.")
    if source["merge_problem"]:
        notes.append("GitHub did not say of every open pull request what stops its merge: "
                     f"{_text(source['merge_problem'], 200)}.")
    elif source["merge_pending"]:
        pending = ", ".join(f"#{number}" for number in source["merge_pending"][:12])
        notes.append(f"GitHub had not worked out whether these pull requests merge when the build stopped asking: "
                     f"{pending}{' and more' if len(source['merge_pending']) > 12 else ''}. None of them reads as "
                     "ready, and the next build asks again.")
    refused = [answer for answer in source["merge_states"].values() if isinstance(answer, dict)
               and (answer.get("refused") or answer.get("unread"))]
    if refused:
        fields = sorted({name for answer in refused for name in answer.get("unread") or ["the pull request itself"]})
        notes.append(f"GitHub left out a part of its answer for {len(refused)} open pull request"
                     f"{'' if len(refused) == 1 else 's'}: {', '.join(fields)}.")
    issues_of: dict[int, list[int]] = {}
    for issue_number, found in sorted(links.items()):
        for link in found:
            issues_of.setdefault(link["pr"], []).append(issue_number)

    def brief(state: dict | None) -> dict | None:
        """A pull request's newest state comment, as the For you, Stack and Review rounds levels show it."""
        if state is None:
            return None
        return {"review_status": state.get("review_status") or "", "rounds": state.get("rounds"),
                "url": state.get("url"), "unreadable": bool(state.get("unreadable"))}

    def pull_view(pull: dict) -> dict:
        """An open pull request toward dev as the For you and Stack levels show it."""
        number = pull["number"]
        known = pull_records[number]
        head = (pull.get("head") or {}).get("sha")
        head = head if isinstance(head, str) and HEAD_SHA.fullmatch(head) else ""
        stage, decided = derive_stage({"state": "open"}, [{
            "number": number, "kind": "closes", "state": "open", "draft": known["draft"],
            "owner_review": known["owner_review"], "owner_review_url": known["owner_review_url"],
            "stacked_on": known["stacked_on"], "merge_reasons": known["merge"]["reasons"]}])
        read = number in checked
        runs = source["check_runs"].get(head) if read else None
        reviews = source["reviews"].get(str(number)) if read else None
        if known["stacked_on"]:
            ready, why = False, f"it is stacked on #{known['stacked_on']}, which merges first"
        elif known["draft"]:
            ready, why = False, "it is a draft"
        elif known["hold"]:
            ready, why = False, "the pipeline holds it for your decision"
        elif not read:
            ready, why = False, "its check runs and reviews were not read"
        elif known["self_development"] and (known["autodev"] is None or known["autodev"].get("unreadable")):
            # Without a readable state comment of its pipeline the map cannot tell a hold from none.
            ready, why = False, "no readable state comment of its pipeline was read, so a hold cannot be ruled out"
        else:
            ready, why = merge_ready(head, runs, reviews, known["merge"])
        url = _url(pull.get("html_url"), repo)
        return {
            "number": number, "title": known["title"],
            "url": url if url == f"https://github.com/{repo}/pull/{number}" else None, "head": head,
            "base": _text((pull.get("base") or {}).get("ref"), 120), "stacked_on": known["stacked_on"],
            "draft": known["draft"], "self_development": known["self_development"], "stage": stage,
            "rule": decided["text"], "hold": known["hold"], "comment": known["owner_review_url"],
            "autodev": brief(known["autodev"]),
            "notice": known["notice"], "issues": issues_of.get(number, []), "checked": read,
            "ci": ci_summary(runs), "bots": bot_state(head, runs, reviews), "threads": known["merge"]["threads"],
            "merge": {key: known["merge"][key] for key in ("state", "reasons")}, "ready": ready, "why": why,
        }

    open_toward = {number: pull for number, pull in pulls.items() if pull.get("state") == "open"}
    # The cloud's self-development pull requests as chains from dev upward.
    stack = [dict(pull_view(open_toward[number]), depth=depth) for number, depth in stack_order(
        {number for number in open_toward if pull_records[number]["self_development"]}, toward_dev)]

    def rounds_view(pull: dict) -> dict:
        """An open pull request toward dev with its review rounds, from the reviews and review comments read
        for it, and on a self-development one the autodev round limit and the rounds its pipeline's own state
        names: the count the gate compares with that limit, which the rounds read can differ from."""
        number = pull["number"]
        known = pull_records[number]
        state = known["autodev"] or {}
        own = state.get("rounds") if known["self_development"] and not state.get("unreadable") else None
        read = number in checked
        found = review_rounds(source["reviews"].get(str(number)) if read else None,
                              source["review_comments"].get(str(number)) if read else None)
        cut = any(f"{kind} of #{number}" in source["truncated"] for kind in ("reviews", "review comments"))
        url = _url(pull.get("html_url"), repo)
        # The repeated path is found on every file of each round, by the path as its findings name it; only the
        # list each round shows is cut, and only the paths shown are shortened.
        repeat = repeated_path(found) if found else None
        if repeat:
            repeat["path"] = _text(repeat["path"], PATH_SHOWN)
        shown = [dict(entry, files=_shown_files(entry["files"])) for entry in found or []]
        return {
            "number": number, "title": known["title"],
            "url": url if url == f"https://github.com/{repo}/pull/{number}" else None,
            "base": _text((pull.get("base") or {}).get("ref"), 120), "stacked_on": known["stacked_on"],
            "draft": known["draft"], "self_development": known["self_development"], "autodev": brief(known["autodev"]),
            "read": found is not None, "complete": found is not None and not cut,
            "why": "" if found is not None else ("it is a draft, whose reviews the map does not read" if known["draft"]
                                                 else "its reviews were not read"),
            "limit": round_limit(state)[0] if known["self_development"] else None,
            "pipeline_rounds": own if _is_int(own) and own >= 0 else None,
            "count": None if found is None else len(found), "rounds": shown, "repeat": repeat,
        }

    rounds = sorted((rounds_view(pull) for pull in open_toward.values()),
                    key=lambda row: (row["repeat"] is None, row["count"] is None, -(row["count"] or 0), -row["number"]))
    changes = change_feed(source, repo, now, pipeline)
    if changes["cut"]:
        notes.append(f"The Changes level shows the newest {CHANGE_LIMIT} of the {sum(changes['counts'].values())} "
                     f"changes of the last {CHANGE_DAYS} days.")

    # The owner's pull requests: a member's that is not self-development and that no mapped issue names.
    # The map matches no login but Copilot's, so it cannot tell the owner from another member.
    owner_pulls = [pull_view(pull) for pull in sorted(
        (pull for number, pull in open_toward.items()
         if not pull_records[number]["self_development"] and own_branch(pull, repo)
         and pull.get("author_association") in TRUSTED_ASSOCIATIONS
         and not set(issues_of.get(number, [])) & set(places)),
        key=lambda pull: (pull.get("updated_at") or "", pull["number"]), reverse=True)]

    decisions = [{"kind": "pull", "number": number, "title": known["title"], "url": known["url"],
                  "why": known["owner_review"], "comment": known["owner_review_url"],
                  "issues": issues_of.get(number, []), "merge": known["merge"]["reasons"]}
                 for number, known in sorted(pull_records.items()) if known["state"] == "open" and known["hold"]]
    shown = {int(number): issue for number, issue in issues.items()} | {issue["number"]: issue for issue in unplaced}
    for number, issue in sorted(shown.items()):
        if issue["state"] == "open" and OWNER_HOLD_LABEL in _labels(issues_seen.get(number) or {}):
            decisions.append({"kind": "issue", "number": number, "title": issue["title"], "url": issue["url"],
                              "why": f"labelled {OWNER_HOLD_LABEL}: autodev stopped on blockers and needs you",
                              "stage": issue["stage"], "wave": issue["wave"]})
    risk_since = _iso(now - dt.timedelta(days=RECENT_RISK_DAYS))
    owner = {
        "decisions": decisions,
        "ready": [view for view in (pull_view(pull) for pull in candidates) if view["ready"]],
        # A close report is written in draft mode: what it proposes waits for the owner until the report
        # is closed.
        "close_reports": [report for report in reports if report["state"] == "open"],
        "risks": [risk for risk in risks if (risk["created_at"] or "") >= risk_since],
        "risk_days": RECENT_RISK_DAYS,
        # The bot-round limit the map assumes for a state comment that names none (round_limit).
        "bot_round_limit": BOT_ROUND_LIMIT,
    }
    owner["count"] = sum(len(owner[key]) for key in ("decisions", "ready", "close_reports", "risks"))

    label_counts = {label: 0 for label in AUTODEV_LABELS}
    for item in open_items:
        for label in _labels(item):
            if label in label_counts:
                label_counts[label] += 1
    latest = _newest(events)
    states = [event for event in events if event["kind"] == "state"]
    selections = sorted((event for event in events if event["kind"] == "selection"),
                        key=lambda event: event.get("updated_at") or "", reverse=True)[:6]
    newest_report = max(reports, key=lambda report: report["created_at"] or "", default=None)
    # The usage gate as the newest trusted comment with a GATE line states it, parsed from the whole line: the
    # event's gate is only the text shown, cut to its display length.
    gated = _newest([event for event in events if event["gate"]])
    gate = None
    if gated is not None:
        comment = next(comment for event, comment in pipeline if event is gated)
        whole = _gate_line((comment.get("body") or "").replace("\r\n", "\n").split("\n"))
        gate = dict(parse_gate(whole), text=gated["gate"], url=gated["url"], number=gated["number"],
                    when=gated["updated_at"])
    return {
        "schema": SCHEMA,
        "generated_at": _iso(now),
        "mode": mode,
        "repository": repo,
        "roadmap": {key: roadmap[key] for key in ("title", "snapshot", "open_at_snapshot", "rate_per_week", "w0")}
                   | {"themes": [{key: theme[key] for key in ("name", "planned", "level", "wave", "summary")}
                                 | {"count": len(theme["issues"])} for theme in roadmap["themes"]]},
        "waves": waves,
        "issues": issues,
        "unplaced": unplaced,
        "owner_pulls": owner_pulls,
        "owner": owner,
        "stack": stack,
        "changes": changes,
        "rounds": rounds,
        "counts": {"mapped": totals, "unplaced": unplaced_counts},
        "promotion": promotion,
        "autodev": {
            "latest": latest, "state": _newest(states), "step": pipeline_step(latest, newest_report),
            "selections": selections, "close_reports": reports[:8], "risks": risks, "labels": label_counts,
            "comments_read": len(source["comments"]), "trusted_comments": len(events),
            "comments_since": source.get("comments_since"), "gate": gate,
        },
        "source": {"mode": mode, "requests": source["requests"], "truncated": source["truncated"],
                   "missing": missing, "notes": notes, "merge_pending": source["merge_pending"]},
    }


# --- the site -------------------------------------------------------------------------------------

def write_site(out: Path, data: dict, templates: Path = TEMPLATES) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name in SITE_FILES:
        target = out / name
        shutil.copyfile(templates / name, target)
        written.append(target)
    target = out / "data.json"
    # GitHub text may hold a lone surrogate, which strict UTF-8 cannot encode: replace it rather than
    # let one comment stop the build.
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    target.write_bytes(text.encode("utf-8", errors="replace"))
    written.append(target)
    return written


def _parse_now(value: str | None) -> dt.datetime:
    if not value:
        return dt.datetime.now(dt.timezone.utc)
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, type=Path, help="directory to write the site into")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""), help="OWNER/NAME")
    parser.add_argument("--roadmap", type=Path, default=ROOT / "docs" / "roadmap.md")
    parser.add_argument("--fixture", type=Path, help="build offline from this fixture instead of GitHub")
    parser.add_argument("--now", help="the build time as ISO 8601 (default: now, or the fixture's)")
    args = parser.parse_args(argv)
    try:
        roadmap = parse_roadmap(args.roadmap.read_text(encoding="utf-8"))
        if args.fixture:
            source = read_fixture(args.fixture)
            repo = args.repo or "IEZhu/Agents"
            now = _parse_now(args.now or source.get("now"))
            mode = "fixture"
        else:
            token = os.environ.get("GITHUB_TOKEN", "")
            if not token or not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
                parser.error("a live build needs GITHUB_TOKEN in the environment and --repo OWNER/NAME")
            repo = args.repo
            now = _parse_now(args.now)
            source = read_live(GitHub(token), repo, roadmap["snapshot"], now)
            mode = "live"
        data = build_data(roadmap, source, repo, now, mode)
        written = write_site(args.out, data)
        # The workflow builds once more soon after a build that still had an unknown merge state.
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"merge_pending={len(source['merge_pending'])}\n")
    except (RoadmapError, SourceError, OSError, ValueError) as error:
        print(f"roadmap_map: {error}", file=sys.stderr)
        return 1
    mapped = data["counts"]["mapped"]
    print(f"roadmap_map: {mode} build, {len(data['issues'])} mapped issues "
          f"({', '.join(f'{count} {stage}' for stage, count in mapped.items() if count)}), "
          f"{len(data['unplaced'])} unplaced, {data['owner']['count']} items for you, "
          f"{len(data['owner_pulls'])} of your pull requests, {len(data['stack'])} in the autodev stack, "
          f"{len(data['changes']['events'])} changes in {CHANGE_DAYS} days, review rounds of "
          f"{sum(1 for row in data['rounds'] if row['read'])} pull requests, "
          f"{len(source['merge_states'])} merge states with {len(source['merge_pending'])} still unknown, "
          f"{source['requests']} requests, wrote {len(written)} files to {args.out}")
    for note in data["source"]["notes"]:
        print(f"roadmap_map: note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

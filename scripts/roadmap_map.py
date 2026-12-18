"""Build the live roadmap map: parse docs/roadmap.md, read GitHub, write a static site.

The site is the page under ``scripts/templates/roadmap-map/`` plus ``data.json``, which this
script derives from the roadmap document and from read-only GitHub REST calls: the open
issues, the issues closed since the roadmap's snapshot date, the open pull requests into any
branch (of which it keeps those into ``dev`` and the autodev ones stacked on them), the pull
requests into ``dev`` closed up to 90 days before it, the last promotion of ``dev`` to ``main``,
the cloud autodev pipeline's marked comments, and the check runs and reviews of the open pull
requests into ``dev`` that no issue on the map accounts for. It refuses a repository that is not public, because the
site is. The page fetches nothing from GitHub itself. Standard library only, so the Pages workflow
needs no install step.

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
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "scripts" / "templates" / "roadmap-map"
SITE_FILES = ("index.html", "map.css", "map.js", "favicon.svg")
SCHEMA = 1

API = "https://api.github.com"
# One run stays far below the 1,000 requests per hour per repository that GITHUB_TOKEN gets.
MAX_REQUESTS = 40
PAGE_BOUNDS = {"open_issues": 6, "closed_issues": 3, "open_pulls": 2, "closed_pulls": 5, "main_pulls": 1,
               "comments": 5, "close_reports": 1, "risks": 1}
COMMENT_DAYS = 14
# Pull requests merged into dev stay the evidence of a delivered issue until the issue is closed, which
# can be long after the roadmap's snapshot, so closed pull requests are read this far before it.
PULL_LOOKBACK_DAYS = 90
# An open pull request into dev that no issue on the map accounts for waits for the owner once its head
# is green and both review bots finished on it. At most this many, updated most recently, are checked,
# with two requests each: the check runs on the head and the reviews.
OWNER_PULL_CANDIDATES = 6
CHECK_PASSED = frozenset({"success", "neutral", "skipped"})
CODERABBIT_CHECK = ("CodeRabbit", "coderabbitai")  # the check run's name and its GitHub App's slug
# A bot account's fixed login, matched to recognise Copilot's reviews; no login is ever published.
COPILOT_REVIEWER = "copilot-pull-request-reviewer[bot]"
HEAD_SHA = re.compile(r"[0-9a-f]{40}")

MARKER = "<!-- autodev -->"
SELECTION_MARKER = "<!-- autodev:selection -->"
STATE_PREFIX = "<!-- autodev:state "
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
AUTODEV_LABELS = ("autodev", "autodev:ready", "autodev:next", "autodev:in-progress", "autodev:blocked",
                  "autodev:risk", "autodev:skip", "autodev:close-report")
REVIEW_COMPLETE = frozenset({"complete", "complete_with_followups"})

STAGES = ("queued", "ready", "next", "in_progress", "in_review", "waiting_for_owner", "in_dev", "done",
          "dropped", "blocked")
# The rules in the order they are tried; the first that matches decides the stage.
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
ISSUE_REF = re.compile(r"(?<![\w/])#(\d{1,9})\b")
CLOSE_REPORT_TITLE = re.compile(r"^Close report:\s*#(\d{1,9})(?!\d)\s*(.*)$")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class RoadmapError(ValueError):
    """docs/roadmap.md lacks a part the map is built from."""


class SourceError(RuntimeError):
    """A GitHub read failed or would exceed its bounds."""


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
    """Read-only REST pages with a hard request budget, redirects included; the token never leaves
    api.github.com."""

    def __init__(self, token: str, max_requests: int = MAX_REQUESTS, opener=None):
        self.token = token
        self.max_requests = max_requests
        self.requests = 0
        self.opener = opener or urllib.request.build_opener(SameHostRedirects(self._spend)).open

    def _spend(self):
        """Count one request against the budget, or refuse it."""
        if self.requests >= self.max_requests:
            raise SourceError(f"request budget of {self.max_requests} reached")
        self.requests += 1

    def _get(self, url: str):
        if not url.startswith(API + "/"):
            raise SourceError(f"refusing to send the token outside {API}: {url}")
        self._spend()
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {self.token}", "User-Agent": "roadmap-map"})
        try:
            with self.opener(request, timeout=30) as response:
                body = json.load(response)
                link = response.headers.get("Link", "")
        except Exception as error:  # noqa: BLE001 - every failure ends the run with its reason
            raise SourceError(f"GET {url.split('?')[0]} failed: {error}") from error
        return body, _next_link(link)

    def item(self, path: str) -> dict:
        """One object, such as the repository itself."""
        body, _ = self._get(f"{API}{path}")
        if not isinstance(body, dict):
            raise SourceError(f"GET {path} did not return an object")
        return body

    def pages(self, path: str, params: dict, max_pages: int, stop=None) -> tuple[list, bool]:
        """Items of up to max_pages pages; True when more pages were left unread."""
        url = f"{API}{path}?{urllib.parse.urlencode(params)}"
        items: list = []
        for _ in range(max_pages):
            page, following = self._get(url)
            if not isinstance(page, list):
                raise SourceError(f"GET {url.split('?')[0]} did not return a list")
            items.extend(page)
            if not following or (stop and stop(page)):
                return items, False
            url = following
        return items, True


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


def read_live(github: GitHub, repo: str, snapshot: str, now: dt.datetime, mapped=frozenset()) -> dict:
    """The GitHub reads of one run. mapped: the issue numbers the roadmap places in a wave, which
    decide, with the open issues read, which pull requests no issue on the map accounts for."""
    base = f"/repos/{repo}"
    since_snapshot = f"{snapshot}T00:00:00Z"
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

    def holds_promotion(page):
        return any(is_promotion(pull, repo) for pull in page)

    data = {
        "open_issues": read("open_issues", f"{base}/issues", {"state": "open", "per_page": 100}),
        "closed_issues": read("closed_issues", f"{base}/issues",
                              {"state": "closed", "since": since_snapshot, "per_page": 100}),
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
                           stop=holds_promotion),
        "comments": read("comments", f"{base}/issues/comments",
                         {"since": since_comments, "sort": "updated", "direction": "desc", "per_page": 100}),
        "close_reports": read("close_reports", f"{base}/issues",
                              {"labels": "autodev:close-report", "state": "all", "sort": "created", "direction": "desc",
                               "per_page": 30}),
        "risks": read("risks", f"{base}/issues", {"labels": "autodev:risk", "state": "open", "per_page": 50}),
        "check_runs": {},
        "reviews": {},
    }
    # Two reads for each pull request the cheap filters leave, before the visibility check below like
    # every other read. A page that does not hold everything is named on the map like a cut list.
    candidates, _ = owner_pull_candidates(data, mapped, repo)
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
    # The answers of the two reads per checked pull request: check runs by head, reviews by number.
    data["check_runs"] = dict(fixture.get("check_runs", {}))
    data["reviews"] = dict(fixture.get("reviews", {}))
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
        rounds = value.get("rounds")
        return {"unreadable": False, "head": _text(value.get("head"), 40),
                "next_attempt": _text(value.get("next_attempt"), 40),
                "rounds": rounds if isinstance(rounds, int) and not isinstance(rounds, bool) else None,
                "review_status": _text(value.get("review_status"), 60),
                "findings": summarise_findings(value.get("findings"))}
    return None


def _line(lines: list[str], *prefixes: str) -> str:
    for line in lines:
        if line.startswith(prefixes):
            return _text(line, 300)
    return ""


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
        "gate": _line(lines, "GATE ", "Gate:"), "kit": _line(lines, "kit:"),
        "branch": _text(branch.group(1), 120) if branch else "", "head": branch.group(2) if branch and branch.group(2) else "",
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
    "draft", "owner_review": the reason when its pipeline says the review is complete, else "",
    "stacked_on": the open pull request it is stacked on, or None}.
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
    for link in open_links:
        if link.get("owner_review"):
            return rule(4, f"pull request #{link['number']} is open and {link['owner_review']}")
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


def owner_pull_candidates(source: dict, mapped, repo: str) -> tuple[list[dict], int]:
    """The open pull requests into dev, not drafts and from this repository's own branches, that link
    no issue the map shows (one in a wave or in the Unplaced row), updated most recently first and cut
    at OWNER_PULL_CANDIDATES; and how many the cut left out. Only these get their checks read."""
    seen = issues_read(source)
    shown = set(mapped) | {number for number, item in seen.items() if is_unplaced(number, item, mapped)}
    found = []
    for pull in source["open_pulls"]:
        head = pull.get("head") or {}
        name = (head.get("repo") or {}).get("full_name")
        # The head is checked before it goes into a request path.
        if (not isinstance(pull.get("number"), int) or pull.get("state") != "open" or pull.get("draft")
                or ((pull.get("base") or {}).get("ref")) != "dev"
                or not isinstance(name, str) or name.lower() != repo.lower()
                or not isinstance(head.get("sha"), str) or not HEAD_SHA.fullmatch(head["sha"])):
            continue
        if shown & set(link_pulls([pull], repo)):
            continue
        found.append(pull)
    found.sort(key=lambda pull: (pull.get("updated_at") or "", pull["number"]), reverse=True)
    return found[:OWNER_PULL_CANDIDATES], max(0, len(found) - OWNER_PULL_CANDIDATES)


def owner_pull_ready(head: str, check_runs, reviews) -> tuple[bool, str]:
    """Whether a pull request's current head waits only for the owner's merge, and why or why not.

    check_runs: the answer of commits/{head}/check-runs; reviews: the pull request's reviews. At least
    one check ran and every one completed as success, neutral or skipped; CodeRabbit's check run
    succeeded; and Copilot reviewed this head with a body: it leaves an empty COMMENTED review when it
    only replies in a thread. Commit statuses are not read: every check here is a check run."""
    runs = check_runs.get("check_runs") if isinstance(check_runs, dict) else None
    if not isinstance(runs, list):
        return False, "its check runs were not read"
    runs = [run for run in runs if isinstance(run, dict)]
    if not runs:
        return False, "no check ran on its head"
    total = check_runs.get("total_count")
    if isinstance(total, int) and total > len(runs):
        return False, f"its head has {total} check runs, more than the page read"
    for run in runs:
        if run.get("status") != "completed":
            return False, f"check {_text(run.get('name'), 80)} is {_text(run.get('status'), 30)}"
        if run.get("conclusion") not in CHECK_PASSED:
            return False, f"check {_text(run.get('name'), 80)} concluded {_text(run.get('conclusion'), 30)}"
    name, slug = CODERABBIT_CHECK
    if not any(run.get("name") == name and (run.get("app") or {}).get("slug") == slug
               and run.get("conclusion") == "success" for run in runs):
        return False, "CodeRabbit's check run did not succeed on its head"
    if not any(isinstance(review, dict) and (review.get("user") or {}).get("login") == COPILOT_REVIEWER
               and review.get("commit_id") == head and (review.get("body") or "").strip()
               for review in reviews or []):
        return False, "Copilot has not reviewed its head with a body"
    return True, f"every check passed or was skipped, and both review bots finished on head {head[:7]}"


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
    for pull in source["main_pulls"]:
        if is_promotion(pull, repo) and (promotion is None or pull["merged_at"] > promotion["merged_at"]):
            promotion = {"number": pull["number"], "url": _url(pull.get("html_url"), repo),
                         "merged_at": pull["merged_at"], "title": _text(pull.get("title"), 120)}

    events = [classify_comment(comment, repo) for comment in source["comments"] if trusted(comment)]
    by_number: dict[int, dict[str, list]] = {}
    for event in events:
        if event["number"] is not None:
            by_number.setdefault(event["number"], {}).setdefault(event["kind"], []).append(event)

    pull_records: dict[int, dict] = {}
    for number, pull in pulls.items():
        kinds = by_number.get(number, {})
        state = _newest(kinds.get("state", []))
        note = _newest([event for event in kinds.get("note", []) if event.get("headline")])
        state_view = None
        if state is not None:
            state_view = dict(state["state"], url=state["url"], when=state["updated_at"], gate=state["gate"],
                              kit=state["kit"])
        merged_at = pull.get("merged_at")
        stacked_on = toward_dev.get(number) if pull.get("state") == "open" else None
        pull_records[number] = {
            "number": number, "title": _text(pull.get("title"), 160), "url": _url(pull.get("html_url"), repo),
            "state": pull_state(pull), "draft": bool(pull.get("draft")), "merged_at": merged_at,
            "released": bool(merged_at and promotion and merged_at < promotion["merged_at"]),
            "branch": _text(((pull.get("head") or {}).get("ref")), 120), "autodev": state_view,
            # A stacked pull request waits for the one below it, not for the owner's merge.
            "owner_review": "" if stacked_on else owner_review(state, note, (pull.get("head") or {}).get("sha")),
            "stacked_on": stacked_on,
            "headline": note["headline"] if note else "",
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
                      "url": _url(item.get("html_url"), repo), "issues": named[:20]})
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
                                "stacked_on": pull["stacked_on"]})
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

    # The pull requests that no issue on the map accounts for and that wait only for the owner's merge.
    candidates, unchecked = owner_pull_candidates(source, places, repo)
    owner_pulls = []
    for pull in candidates:
        number, head = pull["number"], pull["head"]["sha"]
        ready, why = owner_pull_ready(head, source["check_runs"].get(head), source["reviews"].get(str(number)))
        if not ready:
            continue
        url = _url(pull.get("html_url"), repo)
        owner_pulls.append({"number": number, "title": _text(pull.get("title"), 160), "head": head, "why": why,
                            "url": url if url == f"https://github.com/{repo}/pull/{number}" else None})
    if unchecked:
        notes.append(f"Waiting for you checks only the {OWNER_PULL_CANDIDATES} most recently updated open pull "
                     f"requests into dev that no issue on the map names; {unchecked} more "
                     f"{'was' if unchecked == 1 else 'were'} not checked.")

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
        "counts": {"mapped": totals, "unplaced": unplaced_counts},
        "promotion": promotion,
        "autodev": {
            "latest": latest, "state": _newest(states), "step": pipeline_step(latest, newest_report),
            "selections": selections, "close_reports": reports[:8], "risks": risks, "labels": label_counts,
            "comments_read": len(source["comments"]), "trusted_comments": len(events),
            "comments_since": source.get("comments_since"),
        },
        "source": {"mode": mode, "requests": source["requests"], "truncated": source["truncated"],
                   "missing": missing, "notes": notes},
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


# A branch name the page shows: what git allows in a branch, narrowed to the plain characters this
# repository's branches use, so an odd name is left out rather than quoted.
BRANCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")
# A commit ID of a SHA-1 or a SHA-256 repository.
COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
GIT_TIMEOUT_SECONDS = 10


def read_checkout(root: Path = ROOT) -> dict | None:
    """The branch and commit of the checkout at ``root``, so the page can say what it was built from.

    The workflow builds from whichever branch it checked out, so the page names it rather than
    assume ``main`` (#969). A detached checkout, or a branch whose name has other characters than
    ``BRANCH_NAME`` allows, gives a commit and no branch. Only ``root``'s own repository counts:
    without a ``.git`` there, an enclosing repository is never read, and git runs without the
    caller's ``GIT_*`` variables, so an inherited ``GIT_DIR`` cannot point it elsewhere, and with
    its search stopped at ``root``, so a ``.git`` there that is not a repository does not let it
    read the one around it either. Without git, on a time-out or on any git error in either read
    this returns None and the page says nothing about it: the build never fails for want of this
    line. Only ``rev-parse`` and ``symbolic-ref`` run, which read refs and start no hook.
    """
    if not os.path.exists(root / ".git"):  # False, not an error, on any OSError
        return None
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.realpath(root))

    def git(*args: str) -> tuple[int, str] | None:
        try:
            done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                                  errors="replace", env=env, timeout=GIT_TIMEOUT_SECONDS, check=False)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return done.returncode, (done.stdout or "").strip()

    read = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    commit = read[1] if read and read[0] == 0 else ""
    if not COMMIT_ID.fullmatch(commit):
        return None
    # With --quiet a detached HEAD exits 1 and says nothing; any other failure is a git error. The
    # full ref is read, not --short, which answers heads/dev when a tag is also named dev.
    read = git("symbolic-ref", "--quiet", "HEAD")
    if read is None or read[0] not in (0, 1):
        return None
    ref = read[1] if read[0] == 0 else ""
    branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""
    return {"branch": branch if BRANCH_NAME.fullmatch(branch) else None, "commit": commit}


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
            source = read_live(GitHub(token), repo, roadmap["snapshot"], now, mapped=set(issue_places(roadmap)))
            mode = "live"
        data = build_data(roadmap, source, repo, now, mode)
        data["built_from"] = read_checkout()
        written = write_site(args.out, data)
    except (RoadmapError, SourceError, OSError, ValueError) as error:
        print(f"roadmap_map: {error}", file=sys.stderr)
        return 1
    mapped = data["counts"]["mapped"]
    print(f"roadmap_map: {mode} build, {len(data['issues'])} mapped issues "
          f"({', '.join(f'{count} {stage}' for stage, count in mapped.items() if count)}), "
          f"{len(data['unplaced'])} unplaced, {len(data['owner_pulls'])} unlinked pull requests waiting for you, "
          f"{source['requests']} requests, wrote {len(written)} files to {args.out}")
    for note in data["source"]["notes"]:
        print(f"roadmap_map: note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

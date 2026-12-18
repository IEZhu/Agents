# Roadmap map

The roadmap map is a static page on the repository's GitHub Pages site that shows the
[development roadmap](roadmap.md) as it stands now: which issues are being worked on, how far
each wave and task is, and what the cloud autodev pipeline is doing. It looks like the
Agents-Core web UI, in both themes, because it is drawn with that UI's own styles.

A workflow rebuilds it from `docs/roadmap.md` and read-only GitHub REST calls on most events that
change what it shows, such as an issue's state, title or labels, a pipeline comment or a push, and
every 20 minutes as a fallback, which also picks up the rest, such as a pull request's title or
draft state changed without a push ([deployment](#deployment)). The page itself fetches only its
own `data.json`; it never calls the GitHub API.

## Zoom levels

Each level is a hash link, so any view can be bookmarked or shared. Links to GitHub open in a new tab, so the map stays where it was, also inside a page that embeds it.

| Level | Link | What it shows |
|---|---|---|
| 1 Map | `#map` | The summary card (stacked progress bar, a tile per stage, what waits for the owner, including the [pull requests no issue on the map names](#pull-requests-waiting-for-you), what is in work, what is next) and the waves W0 to W9 on a month axis, each bar filled with the wave's stacked progress, with a line for today. W6 is drawn as dashed capacity: it has no issues of its own. Open issues that no theme names are counted in an Unplaced row. |
| 2 Wave | `#wave/W3`, `#wave/unplaced` | The wave's issues as Work map cards in pipeline columns: Queued, Ready/Next, In work, In review, Waiting for you, In dev, Done, then Blocked and Dropped when they hold a card. A tile dims every other stage. |
| 3 Issue | `#issue/640` | The wave with the issue's panel open: its stage and the rule that decided it, its pipeline steps with the current one outlined, its pull requests, autodev state, close report and risk issues, and its links. Escape closes the panel. |
| 4 Server | `#server` | What the cloud autodev shows in public: the newest trusted pipeline comment and state comment, the pipeline Gate, Selection, Implementation, Review rounds, State, Close report with the current step outlined, recent selections with their score tables, close reports, open risk issues, and the count of each autodev label. |

## Stages

`docs/roadmap.md` is parsed, not copied: the Waves table and each wave's section give the
dates, levels, planned counts and lead issues; the Themes and coverage table and each theme's
section give the issue numbers. W0 takes the eight issues its exception sentence names, and every
other wave takes its themes' issues minus those eight, and a theme whose wave the Waves table
lacks stops the build. An open issue that no theme names is unplaced; a close report is never
counted as one, but an issue that only carries the close-report label and fails the report's
checks is.

Each mapped issue gets one stage. The rules are tried in this order and the first that matches
decides; the issue's panel names the rule.

| Rule | Condition | Stage |
|---|---|---|
| 1 | Closed as not planned | dropped |
| 2 | Closed | done |
| 3 | Open, and a pull request that closes it is merged into `dev` | in_dev |
| 4 | Open, and a linked open pull request's pipeline says the review is complete | waiting_for_owner |
| 5 | Open, and a linked pull request is open and not a draft | in_review |
| 6 | Open, and a linked pull request is a draft, or the issue has `autodev:in-progress` | in_progress |
| 7 | Label `autodev:blocked` | blocked |
| 8 | Label `autodev:next` | next |
| 9 | Label `autodev:ready` | ready |
| 10 | Anything else | queued |

A pull request closes an issue when its body has a closing keyword (`close`, `closes`, `closed`,
`fix`, `fixes`, `fixed`, `resolve`, `resolves`, `resolved`, any case, then `#N`) or its branch is
`claude/issue-N-…` or `claude/autodev-N-…`, unless its body says otherwise with `Part of #N` or
`Refs #N` and no closing keyword for N, which makes it a part. A reference qualified with a
repository counts only when that repository is this one: `Closes other/project#640` names another
project's issue and links nothing here. A `Part of #N` link is shown on the issue and counts for
rules 4 to 6, but never makes the issue in_dev. Pull requests merge into `dev`, and GitHub closes
an issue by keyword only on a merge into `main`, so a delivered issue stays open, in_dev, until the
owner closes it or a promotion lands. A merged pull request is marked released when it merged
before the newest promotion of `dev` to `main`.

Rule 4 reads the pull request's newest trusted state comment: `review_status` `complete` or
`complete_with_followups`. A pull request with no state comment falls back to its newest trusted
pipeline comment whose headline (`**Claude autodev (cloud)** · …`) reads `waiting for the owner`,
which is what the cloud pipeline writes today. Either counts only when it records the pull
request's current head (the state's `head`, or the comment's `Branch: … · head …` line): after a
later push that head has not been reviewed, so the issue is in_review again.

The page draws each stage as a Work map status: queued as planned, ready and next as planned with
a ready mark, in_progress as running, in_review as validated, waiting_for_owner as validated with
the `you` badge, in_dev as accepted, done as verified, dropped as superseded and blocked as
blocked. An open `autodev:risk` issue that names an issue adds the risk mark to its card.

## Pull requests waiting for you

A pull request that no issue on the map accounts for, such as a CI or documentation change, has
no stage, so the Map's Waiting for you slot lists it after the issues, as a `PR #N` link to the
pull request on GitHub, once it waits only for the owner's merge. A candidate is an open pull
request into `dev` that is not a draft, comes from a branch of this repository rather than a fork,
and links, by the rules above (a closing keyword, `Part of #N`, or a `claude/issue-N` or
`claude/autodev-N` branch), no issue in a wave or in the Unplaced row. It is listed when, on its
current head:

- at least one check run ran, and every check run completed as `success`, `neutral` or `skipped`;
- the `CodeRabbit` check run of the `coderabbitai` app concluded `success`;
- `copilot-pull-request-reviewer[bot]` left a review of that head (its `commit_id`) with a
  body. Copilot leaves an empty `COMMENTED` review when it only replies in a thread, so an empty
  one does not count.

A candidate that fails any of these is left out. Only the six candidates updated most recently are
checked; when there are more, the map's notes say how many were not. `data.json` keeps each listed
pull request's number, title, link, head and why it is listed, under `owner_pulls`.

## What counts as an autodev record

Only comments and issues whose body starts with the line `<!-- autodev -->` and whose
`author_association` is `OWNER`, `MEMBER` or `COLLABORATOR` count; anything else, including a
quoted copy of a pipeline comment, is ignored. A state comment carries
`<!-- autodev:state {JSON} -->` with `head`, `next_attempt`, `rounds`, `review_status` and
`findings`, and lines starting with `GATE ` (or `Gate:`) and `kit:`. A state block that does not
parse is shown as unreadable; it never stops the build. A selection comment's second line is
`<!-- autodev:selection -->`, followed by its score table. A close report is an issue labelled
`autodev:close-report` titled `Close report: #N …`. A risk issue is an open issue labelled
`autodev:risk` by a member; the issues it names get the risk mark.

The data keeps no author: no account login reaches `data.json`. The only login in a committed
file is that of Copilot's review bot, which the script and the test fixture name to recognise its
reviews. The cloud's run list and its private journal are not visible to the page, which says so.

## What a run reads

`scripts/roadmap_map.py` reads, with the workflow's `GITHUB_TOKEN` (contents, issues, pull
requests and checks: read):

- the open issues, and the issues closed since the roadmap's snapshot date;
- the repository itself, before the lists and again after them, and the run stops unless it is
  public both times, because the site is;
- the open pull requests into any branch, and those into `dev` closed in the 90 days before the
  snapshot date or since, each list most recently updated first, so an issue still open whose
  closing pull request merged in that window, and within the list's page bound, is in_dev. An open
  pull request counts when it targets `dev` or is stacked on one that does: its base is the branch
  of such a pull request from this repository, as the autodev runner stacks a task on the previous
  one; `dev` and `main` are never a stack's base, so a promotion is not stacked on a merge of `main`
  back into `dev`. A stacked pull request never waits for you, since it waits for the one below it;
  its issue is in_review, or in_progress while it is a draft, and the rule names the pull request it
  is stacked on;
- the newest closed pull requests into `main`, until a page holds the last promotion;
- the repository's issue comments of the last 14 days, newest first;
- the `autodev:close-report` and open `autodev:risk` issues;
- for each of the [pull requests that may wait for you](#pull-requests-waiting-for-you) that pass
  the cheap tests first (open, not a draft, from this repository, linking no issue on the map), at
  most six, updated most recently first, two requests of one page of 100 each: the check runs on
  its head (`commits/{sha}/check-runs`) and its reviews (`pulls/{number}/reviews`). These come
  before the second visibility check, like the lists.

Commit statuses are not read: every check this repository runs is a check run, and the combined
status of a head reads `total_count` 0, `state` `pending`.

Every list has a page bound, and a run stays within a budget of 40 requests: at every bound it
makes 38, 26 for the repository and the lists and 12 for six checked pull requests. Today the
repository and the lists take about 17, plus two for each pull request checked, far below the
token's 1,000 requests an hour. A list cut at its bound is named on the map, and so are a checked
pull request's check runs or reviews when one page does not hold them all; a head with more check
runs than the page holds is not listed, since the runs past it are not seen. The token is sent
only to `https://api.github.com`, and a redirect is followed only within it and counts as a
request.

## Build it locally

```bash
# From the committed fixture, without a network; the stages there are synthetic.
python3 scripts/roadmap_map.py --fixture tests/fixtures/roadmap_map/github.json --out /tmp/roadmap-site
python3 -m http.server 8000 --directory /tmp/roadmap-site    # then open http://127.0.0.1:8000/
# From the live repository, with a read-only token in GITHUB_TOKEN:
python3 scripts/roadmap_map.py --repo IEZhu/Agents --out /tmp/roadmap-site
```

The script needs only the standard library. `tests/test_roadmap_map.py` covers the parser, the
stage rules, the trust rule, the pull requests waiting for you with their readiness rule and cap,
the request bounds, the page's content policy and the workflow; the documentation workflow runs
it.

## Deployment

`.github/workflows/roadmap-map.yml` runs on a schedule every 20 minutes, on demand, and on a
push to `main` that changes the roadmap, the script, the page or the workflow. GitHub runs a
schedule, like the events below, only from the default branch's copy of the workflow, so a change
to the workflow takes effect once a promotion of `dev` brings it to `main`.

The schedule is only a fallback: GitHub may start a scheduled run hours late or drop it, and on
2026-12-06 none of the 20-minute slots ran in the six hours after the workflow reached `main`.
The map therefore also rebuilds on the events that change what it shows: an issue opened,
edited, deleted, closed, reopened, labeled or unlabeled, a pipeline comment created, edited or
deleted, a
finished run of the Documentation workflow, which follows every push to a pull request and to
`dev` or `main`, so a merge too, and a successful CodeRabbit check run, often the last step before a
pull request [waits for you](#pull-requests-waiting-for-you). GitHub runs these events from the
default branch's copy of the workflow too, so their runs deploy. A pipeline comment is one whose body opens with the whole
marker line, as the trust rule above reads it. Any other comment, from a bot or from a reader,
a cancelled Documentation run, which a newer one replaced, and any other check run start a run that
builds nothing; that run takes a concurrency group of its own, so it never replaces a build that
waits. GitHub starts no workflow for a check run that GitHub Actions created, so Copilot's review
and the other workflows' checks start none of these events. Nor does a pull request closed without a
merge, or one whose title, body or draft state changes without a push; the schedule or the next
event picks these up. The build job only reads; the deploy job alone holds `pages: write` and
`id-token: write`, in the `github-pages` environment.

The owner does this once: Settings > Pages > Build and deployment > Source: GitHub Actions. The
site's address is then shown there; by default it is `https://iezhu.github.io/Agents/`. GitHub
then creates the `github-pages` environment, whose deployment branch rule normally admits only
the default branch (Settings > Environments shows it). The deploy job also runs only on `main`, so
a manual run from another branch builds and stops there whatever that rule says.

A run that fails, or refuses the repository, publishes nothing and leaves the last published map in
place; the page names the time its data was read, so a stale map shows its age. To withdraw a
published map, for example after removing an issue it copied, unpublish the site in Settings > Pages
or let a later run replace it.

### Which branch the map shows

The site is built from whichever branch the build job checked out, so the page says which: the
summary line of the Map level and the sync chip's tooltip read "built from main at" and the
commit's first seven digits, beside the time the data was read. `scripts/roadmap_map.py` takes the
branch and the commit from its own checkout with `git rev-parse` and `git symbolic-ref` and stores
them in `data.json` as `built_from`, with `branch` and `commit`. The branch is read as its full ref,
so a tag of the same name does not turn `dev` into `heads/dev`. `branch` is null for a detached
checkout and for a name that does not start with an ASCII letter or digit, holds characters other
than ASCII letters, digits, `.`, `_`, `/` and `-`, or is longer than 120 characters, and the page
then reads "built from commit" and the seven digits. Only the script's own checkout counts: git
runs without the caller's `GIT_*` variables and stops its search at the checkout, so a tree without
a `.git` of its own, or with one that is not a repository, is never read as the repository around
it. When the commit or the branch cannot be read (no git, no `.git`, a time-out or any git error)
`built_from` is null, the page leaves the words out, and the build goes on. A local build names the local
checkout's branch the same way; a build from the fixture shows it in the summary line only, since
its chip says that the data is the fixture's.

The workflow checks out the branch it runs from, which for the schedule and the events above is
`main`, so a level that exists only on `dev` shows up after the next promotion. To publish the map
from `dev` within one build of a merge there, the `with:` of the build job's `actions/checkout`
step gains one line:

```yaml
        with:
          ref: dev
          persist-credentials: false
```

The build then runs `dev`'s script, roadmap and page with the same read-only token, the deploy job
still runs only from `main`'s copy of the workflow, and the run stays one build within the request
budget above. A merge into `dev` already starts a run through the Documentation workflow. The page
keeps naming the last promotion, so what has been released stays visible. The line also applies to
a manual run started from another branch, which today builds that branch's own script and page and
would then build `dev`'s; `ref: ${{ github.ref == 'refs/heads/main' && 'dev' || github.ref }}`
keeps such a run on its own branch. Cloud self-development never changes `.github/`, so this step
is the owner's (#969). A second site under `/dev/` next to the one from `main` would instead need
two builds, and twice the requests, in every run.

What stays `main`'s is the workflow file itself: the build job's permissions, its command line and
its Python version. A change on `dev` that needs a change to one of them runs without it until the
next promotion, so it has to keep working with `main`'s copy until then. If it does not, every
build fails and deploys nothing, the published map stays at the last good build, and its sync chip
turns to the warning tone after 90 minutes.

Nothing stands between a merge into `dev` and the public page: a Documentation run that failed on
`dev`'s newest commit still starts a build of it, and so does the next schedule or issue event. A
page that draws wrongly is taken back by a revert on `dev`, or by removing the line on `main`;
Settings > Pages unpublishes the site at once.

The words name the build of `data.json`, not the page code a reader's tab is running: an open tab
fetches `data.json` again every five minutes but keeps the script it first loaded, so after a
deployment it names the newer commit until it is reloaded.

## Design source

`scripts/templates/roadmap-map/map.css` copies, verbatim, the token blocks (light, and the two
identical dark blocks behind the Auto, Light and Dark switch), the header, chips, tabs, buttons,
the Work map's summary, cards, status mapping, detail panel and responsive rules, and the landing
page's cards and diagram from `src/daemon/flows_ui.html`; `index.html` copies its icon sprite.
Only the rules after the ROADMAP MAP banner are the page's own. When the web UI's tokens change,
copy them again: `tests/test_roadmap_map.py` fails while the token blocks differ.

# Roadmap map

The roadmap map is a static page on the repository's GitHub Pages site that shows the
[development roadmap](roadmap.md) as it stands now: which issues are being worked on, how far
each wave and task is, what waits for the owner, and what the cloud autodev pipeline is doing. It
looks like the Agents-Core web UI, in both themes, because it is drawn with that UI's own styles.

A workflow rebuilds it from `docs/roadmap.md` and read-only GitHub requests on most events that
change what it shows, such as an issue's state, title or labels, a pipeline comment, a push or the
end of a pull request's checks. A schedule picks up the rest, such as a review thread resolved or a
pull request's title changed without a push; it is set to every 20 minutes, and GitHub starts it
every few hours ([deployment](#deployment)). The page itself fetches only its own `data.json`; it
never calls the GitHub API.

## Zoom levels

Each level is a hash link, so any view can be bookmarked or shared, and the header's tabs open Map, Wave, For you, Stack, Changes, Review rounds and Server. Links to GitHub open in a new tab, so the map stays where it was, also inside a page that embeds it.

| Level | Link | What it shows |
|---|---|---|
| 1 Map | `#map` | The summary card (stacked progress bar and a tile per stage, which count the issues of the waves and the unplaced ones together, what waits for the owner, led by the count of the [For you](#for-you) level, which opens it, and followed by [the owner's pull requests](#pull-requests-waiting-for-you) that are ready to merge, what is in work, what is next) and the waves W0 to W9 on a month axis, each bar filled with the wave's stacked progress, with a line for today. W6 is drawn as dashed capacity: it has no issues of its own. Open issues that no theme names are counted in an Unplaced row. |
| 2 Wave | `#wave/W3`, `#wave/unplaced` | The wave's issues as Work map cards in pipeline columns: Queued, Ready/Next, In work, In review, Waiting for you, In dev, Done, then Blocked and Dropped when they hold a card. A tile dims every other stage. |
| 3 Issue | `#issue/640` | The wave with the issue's panel open: its stage and the rule that decided it, with a link to the pipeline comment when rule 4 decided, its pipeline steps with the current one outlined, its pull requests, autodev state, close report and risk issues, and its links. Escape closes the panel. |
| 4 Server | `#server` | What the cloud autodev shows in public: the newest trusted pipeline comment and state comment, the pipeline Gate, Selection, Implementation, Review rounds, State, Close report with the current step outlined, recent selections with their score tables, close reports, open risk issues, and the count of each autodev label. |
| 5 For you | `#owner` | What waits for the owner, a tile per group in the summary card and a card per group under it: decisions, pull requests ready to merge, close reports, risk issues of the last seven days, and the owner's own pull requests with their checks, review bots and threads ([For you](#for-you)). |
| 6 Stack | `#stack` | The cloud's open self-development pull requests from `dev` upward, each with its base, stage, checks, open threads, autodev state and a notice of a held stack update or a conflict ([the autodev stack](#the-autodev-stack)), then the usage gate's newest line as a bar and its values ([the usage gate](#the-usage-gate)). |
| 7 Changes | `#changes` | What changed in the last 1, 3 or 7 days before the data was read, newest first under a heading per day: pull requests opened and merged, issues opened and closed, close reports, risk issues, pipeline state changes, unverified state reports and the owner's decisions, each with its time and link, and a tile per kind with its count. The window's switch keeps the last choice in the viewer's browser ([Changes](#changes)). |
| 8 Review rounds | `#rounds` | A row per open pull request toward `dev`: its bot rounds as a strip of findings by severity, the autodev round limit on a self-development one, judged by the round count its pipeline's state names, and a flag naming the file or folder where findings landed three rounds in a row ([Review rounds](#review-rounds)). |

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
| 4 | Open, and a linked open pull request waits for the owner: its pipeline says the review is complete, or holds a self-development pull request for the owner's decision | waiting_for_owner, or blocked while something [stops the merge](#what-stops-a-merge) |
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

Rule 4 also takes a self-development pull request that the pipeline holds for the owner's
decision. A self-development pull request has the label `autodev` and a branch
`claude/autodev-N-…` of this repository, as [the autodev gate](../flows/autodev-gate.md#rules)
defines it. The newest state comment that its pipeline wrote holds it when:

- `review_status` is `blocked` for the pull request's current head. After a later push the gate
  resumes the pull request, so a block recorded for an older head does not count;
- `rounds` reached the bot-round limit, `max_bot_rounds` of the autodev flows. The map cannot read
  the runner's configuration, so it uses the `max_bot_rounds` that the state's JSON names, a
  positive whole number, and otherwise assumes the flows' default of 3; the reason says which of
  the two applies. The gate never resumes the pull request after the limit, so there
  `review_status` `blocked`, or `findings` that list or count any while `review_status` is not
  `complete` or `complete_with_followups`, holds it at any head.

The pipeline opens a self-development pull request and writes its state comments with one account,
so on such a pull request a trusted state comment counts only when the account that opened the
pull request wrote it. The gate counts a state comment only when its run records name it and
ignores any other marked comment, however well formed; those records are not public, and the
pull request's author is the closest sign of them the map can read. A marked state comment of
another member therefore neither holds such a pull request nor lifts its hold, and rule 4's
completion reads the same state there. The account is compared by its numeric id, which never
reaches `data.json`.

A hold counts on a stacked pull request too: a completed review there waits for the one below it,
but a decision is the owner's wherever the pull request sits. The rule's text names the reason, the
issue's panel links the state comment, and `rule.url` in `data.json` holds the link of whichever
comment decided rule 4.

The page draws each stage as a Work map status: queued as planned, ready and next as planned with
a ready mark, in_progress as running, in_review as validated, waiting_for_owner as validated with
the `you` badge, in_dev as accepted, done as verified, dropped as superseded and blocked as
blocked. An open `autodev:risk` issue that names an issue adds the risk mark to its card.

### What stops a merge

A pull request that rule 4 picks waits for the owner only while it can be merged. For every open
pull request toward `dev` the build asks GitHub's GraphQL API whether it merges, which of its review
threads are resolved and how the checks on its head ended. While something stops the merge, the
issue is blocked and does not count as waiting for the owner. Its card, its panel and the summary
say why; the Blocked slot of the summary begins with these issues and names every one of them:

- `conflicts with dev`: GitHub says that it does not merge into its base. A stacked pull request
  names the one below it, as in `conflicts with #950`;
- `2 threads open`: the review threads that nobody has resolved, wherever their lines are now. A
  resolved thread never counts;
- `checks failed:` and their names: the checks that ended in anything but success, skipped or
  neutral, a cancelled one included, as GitHub's own summary of a head counts them. Three are named
  and the rest counted. When a workflow ran again on the same head, only its newer run counts;
- `checks running`: a check has not ended yet, or still waits for a machine;
- `no check ran`: nothing ran on the head. GitHub starts no pull request workflow for a head that
  conflicts, so there only the conflict is named;
- `a review asks for changes`: GitHub's decision over the reviews is changes requested;
- `it is a draft`: the pipeline is done with it, and nobody has marked it ready for review;
- `merge state not known yet`: GitHub had not said whether it merges when the build stopped asking.

The ruleset of `dev` also asks for one approving review. The map does not name it: the owner is the
one to give it or to pass over it, so it is part of what a pull request waits for.

What the map could not read never passes for good. `not every thread was read` and `not every check
was read` stand for what lies past a page of 100 or what GitHub refused, `GitHub gave no answer for
it` for a pull request it refused whole, and a pull request pushed
to, retargeted, closed or merged between the reads says so. A note on the Map names what GitHub left
out of its answer. When that is the workflow of a check, re-runs cannot be told apart, so every check
on the head counts, a failed one that a later run passed included. Of several pull requests that rule 4
picks for an issue, one that can be merged decides.

A pull request that the pipeline holds for the owner's decision is no exception: while something
stops its merge, its issue is blocked on the map. The decision itself stays under
[For you](#for-you) and in its count.

GitHub works out whether a pull request merges only once it is asked, answers `UNKNOWN` until then,
and starts over for every pull request after each push to `dev`. So while one is unknown the build
asks again after 4, 8, 15 and 30 seconds, at most 5 requests, each for all pull requests, and it
starts no pause that would end more than 90 seconds after the first request. On 2026-12-26 a push to
`dev` left 22 open pull requests unknown, and the next question, five seconds later, found all of
them known. One still unknown at the end is blocked with those words, no list calls it ready to
merge, a note on the Map names it, and from the next promotion on the same run builds once more
([deployment](#deployment)). A failed request is made again after the same pauses. A refused one is
not, since asking again changes nothing, and the note gives its reason.

## For you

The For you level, `#owner`, gathers what waits for the owner in five groups, and the Map's
Waiting for you slot leads with the count of the first four, a chip that opens the level:

- **Decisions**: the pull requests that [rule 4](#stages) holds for the owner's decision, each with
  its reason, what [stops its merge](#what-stops-a-merge), the state comment and the issues it
  links, then the open issues on the map labelled
  `autodev:blocked`, which the pipeline sets when it stops on blockers and needs the owner. The
  card says that 3 is the default bot-round limit the map assumes, and that a limit the state
  comment names is used instead.
- **Ready to merge**: the checked pull requests that are [ready to merge](#ready-to-merge).
- **Close reports waiting**: the open [close reports](#what-counts-as-an-autodev-record). A close
  report is written in draft mode and lists what its run proposes for the owner's yes, so it waits
  until the owner closes it.
- **Risks of the last 7 days**: the open risk issues opened in the seven days before the build.
- **Your pull requests**: [the owner's pull requests](#pull-requests-waiting-for-you), with their
  checks, review bots and threads.

## Pull requests waiting for you

The owner's pull requests, `owner_pulls` in `data.json`, are the open pull requests toward `dev`
(into it, or stacked on one that reaches it, as [What a run reads](#what-a-run-reads) says) that
come from a branch of this repository rather than a fork, were opened by a member (author
association `OWNER`, `MEMBER` or `COLLABORATOR`), are not self-development pull requests, and that
no issue in a wave names by the rules above (a closing keyword, `Part of #N`, or a `claude/issue-N`
or `claude/autodev-N` branch); one that names only an issue of the Unplaced row is listed. The map
publishes no login and matches none but Copilot's review bot, so it cannot tell the owner's account
from another member's: every member's pull request that is not a self-development one counts as the
owner's.

Each is listed with its base, what [stops its merge](#what-stops-a-merge) and, once it is
[checked](#what-a-run-reads) (a draft never is), its check runs, whether each review bot finished on
its head, and whether it is ready to merge or why not. The Map's Waiting for you slot lists the ones ready to merge after its
issues, as `PR #N` links to the pull requests on GitHub.

### Ready to merge

A checked pull request is ready to merge when it is not a draft, goes into `dev` itself (a stacked
one waits for the one below it), the pipeline does not hold it for a decision, nothing
[stops its merge](#what-stops-a-merge), neither its head nor its base changed while the map read it,
and on that head:

- at least one check run ran, and every check run concluded `success` or `skipped`. A `cancelled`,
  `neutral`, `failure`, `queued` or `in_progress` one is not green, and a head with more check runs
  than one page holds is not ready, since the runs past it are not seen;
- both trusted review bots finished: the `CodeRabbit` check run of the `coderabbitai` app
  concluded `success`, and `copilot-pull-request-reviewer[bot]` left a review of that head (its
  `commit_id`) with a body. Copilot leaves an empty `COMMENTED` review when it only replies in a
  thread, so an empty one does not count, and neither does its answer that it "was unable to review
  this pull request", for a quota or an error, which GitHub records as a review with a body.
  CodeRabbit's own run passes the rule above when it concluded `skipped`, as `Review paused` and
  `Review skipped` do, but only `success` is a review, so a head CodeRabbit skipped or paused is not
  ready (`bot_state` in `scripts/roadmap_map.py`);
- every review thread is resolved, also one whose lines a push has outdated.

The owner's merge rule ([pr-review](../flows/pr-review.md#5-merge-when-ready)) also accepts a
contract-validated review by a model of another family in place of Copilot's. That review is
recorded in the session's working record and report, not in anything the map reads, so the map
shows such a pull request as not ready until Copilot reviews its head. The map does not count
Gemini Code Assist's review either, which the rule accepts too, nor a CodeRabbit review reported as
a successful commit status, since it reads only CodeRabbit's check runs; in both cases it shows the
pull request as not ready. The rule also lets a second
review of an earlier head count when every later commit only fixes review findings or brings in the
target branch unchanged, while the map wants Copilot's review of the current head itself (its
`commit_id`), so there too the map is stricter than the rule and shows the pull request as not
ready.

GitHub's REST answers do not say whether a review thread is resolved; its GraphQL API does, and the
build asks it for every open pull request. That answer decides the last rule: a thread is open until
it is resolved, also once a push has outdated its lines, and a resolved one on current lines no
longer holds a pull request back, as it did while the map read REST alone. On 2026-12-26 that had
shown 2 open threads on #1053 and 3 on #1052, which had none. Whose comment is a thread's last is
still not seen, although [pr-review](../flows/pr-review.md#5-merge-when-ready) checks it before it
calls a pull request ready, so the map can list one as ready to merge while that check holds it back.

The check runs and reviews read are those of the head that the list of open pull requests gave.
GitHub's answer on the merge comes after them and names the head and the base it is about, so a pull
request pushed to or retargeted during the reads, such as onto the branch of the one it now stacks
on, is not ready, and its reason says which of the two happened.

A self-development pull request is ready only when the map read a state comment of its pipeline
and could parse it: a hold older than the comments read, or one in a state that does not parse,
cannot be told from no hold.

## The autodev stack

The Stack level, `#stack`, draws the cloud's open self-development pull requests as chains from
`dev` upward: the top of each chain first, each pull request above the one it is stacked on, `dev`
at the foot. `stack` in `data.json` lists them from `dev` upward. A pull request into `dev`, or
stacked on one that is not a self-development pull request, starts a chain; the ones stacked on it
follow depth first, lower numbers first, each with its `depth`.

Each shows its base branch and the pull request it is stacked on, the stage that rules 4 to 6
would give its issue from this pull request alone, its checks when it was checked, what
[stops its merge](#what-stops-a-merge), its autodev state with a link to the state comment, the
issues it links, and a notice when its newest trusted pipeline comment says that:

- a stack update was held: the comment's first line after the marker, and after a state or
  selection line, starts with `**Autodev: stack update held` or `Stack update held`, as the
  pipeline writes when the branch below does not merge into this one;
- it conflicts with its base: that line's bold lead, or its first sentence when it has none, names
  a conflict.

Only the newest pipeline comment on the pull request counts, so a later one that says neither
clears the notice.

## The usage gate

The Stack level also shows the usage gate as the newest `GATE` line of a trusted pipeline or state
comment states it, `autodev.gate` in `data.json`. The cloud pipeline writes lines such as

```text
GATE {"five_hour": null, "seven_day": 0.04} line 0.9 limit 0.9 stage continue reset 2026-12-22T16:00Z reported open
```

sometimes set as code in backticks, which the map strips. It reads `seven_day` as the seven-day
utilization, `limit` as the cap and `reset` as the reset time, and keeps `five_hour`, `line`,
`stage` and `reported` as they stand; the bar marks `line` dashed and the cap in the danger colour.
A `GATE unknown: {JSON}` line, written when the pipeline met another shape of usage answer, gives
the utilization and the reset time of its `seven_day` object (`utilization`, `resetsAt`) and no
cap. An older `Gate: five_hour 0.05, seven_day 0.07 (max 0.07).` line gives the two utilizations
only, since its `max` is the higher of them. A value that does not parse is left out. The values
are read from the whole line, and `text` keeps the line cut to 300 characters for display.

## Changes

The Changes level, `#changes`, lists what changed in the seven days before the run, newest first
under a heading per day, each change with its time in UTC and its link on GitHub; `changes` in
`data.json` holds those seven days, at most 300 changes. A switch shows the last 1, 3 or 7 days of
them, counted back from the time the data was read, and the summary card counts each kind of change
in the window shown. The page keeps the last choice in the browser's local storage, under
`agents-core.roadmap.changes-days`; where that storage is blocked or missing it shows seven days
and keeps a choice for the visit only. The kinds are:

- **Pull requests opened**: an open pull request toward `dev`, as [What a run reads](#what-a-run-reads)
  defines it, or a closed one into `dev`, at the time it was opened.
- **Pull requests merged**: one merged into `dev`, or into `main` as a promotion is, at the merge.
- **Issues opened** and **issues closed**, at those times; a closed issue with its reason, such as
  not planned. An opened close report or risk issue is a kind of its own.
- **Close reports**: the [close reports](#what-counts-as-an-autodev-record) opened, each with the
  issue it closes.
- **Risk issues**: the issues labelled `autodev:risk` by a member that were opened, each with the
  issues it names.
- **Pipeline changes**: a self-development pull request that the map read turned blocked, waiting
  for the bots or complete. Only the state comments its pipeline wrote count, those of the account
  that opened the pull request, as [rule 4](#stages) reads them. One counts when its
  `review_status` is `blocked`, `waiting_bots`, `complete` or `complete_with_followups` and differs
  from that of the pipeline's state comment before it on the same pull request, among those read;
  the first one read counts too. Its time is when the comment was written or last edited.
- **Unverified state reports**: the same turn in any other trusted state comment, which the map
  cannot tie to the pipeline: another member's on a self-development pull request, and one on a pull
  request that is not a self-development one, on one the map did not read, or on an issue. The
  autodev gate counts a state comment only when its run records name it, so such a comment is shown
  as a report of the status it names, never as a pipeline change, and is compared only with the
  reports before it on the same pull request.
- **Decisions**: a member's comment that is not a pipeline comment and whose first line, once
  Markdown marks are set aside, opens in any case with the owner's decision ("Owner's decision",
  "Owner decisions" or "The owner decided"), with a verdict alone or after the owner ("Approved",
  "Accepted", "Rejected", "Declined" or "Chose", as in "Approved: option A" or "The owner
  approved"), or with "Decision:" or "Decided:". The map shows that first line without the
  mentions it holds; like the rest of the map, it cannot tell the owner's account from another
  member's.

The level makes no request of its own: it sees what the other reads hold, so the comments of the
last 14 days, the newest pages of each list, and the issues closed since the snapshot or in the last
seven days, whichever reaches further back. A list cut at its bound is named on the level.

## Review rounds

The Review rounds level, `#rounds`, has a row for each open pull request toward `dev`, `rounds` in
`data.json`: those with a repeated path first, then those with more rounds; a pull request whose
reviews were not read says why, and a draft's never are.

A round is a head that a trusted review bot reviewed: CodeRabbit, Copilot or Gemini Code Assist left
a review of that head with a body, or a finding on it. Copilot's answer that it "was unable to
review this pull request" is no review, as for [ready to merge](#ready-to-merge). Each head counts
once, in the order the bots first reviewed it, as the
[review flow](../flows/pr-review.md#keep-the-cycle-converging) counts rounds. The three
bots are matched by their numeric account ids, the accounts `src/schedules/gate.py` allowlists:
GitHub names Copilot's account one way on a review and another on an inline comment, and an id
does not change.

The findings of a round are:

- each review thread a bot started on that head (a review comment that replies to none), counted in
  the round of the review it belongs to, else of the commit it was made on, with its file;
- each finding CodeRabbit states only in its review body: one listed with its file under a severity
  group, and an architecture note, unless the body says it is also flagged inline or it belongs to
  an inline finding's entry.

Each finding has the severity its bot gave it, in four bands: high is CodeRabbit's Critical or
Major and Copilot's high, medium is CodeRabbit's Minor and Copilot's medium, low is CodeRabbit's
Trivial or Nitpick and Copilot's low, and unrated is a finding whose severity was not read, as every
finding of Gemini Code Assist is.
CodeRabbit writes its label at the head of each inline comment, and a badge or a severity comment
in its review body; Copilot names each finding's severity in its review body, beside the link to
the finding's thread.

The strip draws a column per round, its findings stacked by severity with the highest at the foot,
each column as tall as its share of the pull request's busiest round; a round without findings is a
short tick.

On a self-development pull request the row also has the autodev round limit, the `max_bot_rounds`
its state comment names or else the default 3, as for [rule 4](#stages), and the pipeline's own
count of its rounds: the `rounds` of the newest state comment its pipeline wrote, the count the
gate compares with the limit. That count can differ from the rounds the strip draws: the map
rebuilds those from the bots' public reviews and review comments, one page of each, while the
pipeline records its own count of the bot rounds, each head with a completed bot review, as of that
comment's last edit. The row judges the limit by the pipeline's count, and only when one page held
every review and review comment of the pull request. Then the strip has an empty slot for each round
left before the limit and a dashed line after the limit's round, counted back from the newest round
read, which stands for the pipeline's latest; the chip says whether the pull request is at or past
the limit and names both counts where they differ; and the summary's "at the round limit" tile
counts the row. A row without the pipeline's count, or whose reviews or review comments did not fit
one page, draws neither and says the rounds left are unknown.

A pull request is flagged when three or more rounds in a row have findings in the same file, or,
failing that, in the same folder: a file's own folder, never the repository's root. The review flow
reads findings that keep landing in one component as a sign of its design. The flag names the path
and its rounds; with several, the longest run wins, then the one with more findings in it. The path
is found on every file of each round, though `data.json` lists only the 20 files of a round with the
most findings, so a path past those 20 is still flagged. Each file is the path exactly as its
findings name it: `data.json` shows a path with its runs of white space collapsed and cut to 200
characters, yet two files whose shown names match are still two files.

The rounds come from the reviews and review comments the map reads for at most twelve pull requests
([What a run reads](#what-a-run-reads)), one page of 100 each; when a page does not hold them all,
the row says that later rounds may be missing.

## What counts as an autodev record

Only comments and issues whose body starts with the line `<!-- autodev -->` and whose
`author_association` is `OWNER`, `MEMBER` or `COLLABORATOR` count; anything else, including a
quoted copy of a pipeline comment, is ignored. A state comment carries
`<!-- autodev:state {JSON} -->` with `head`, `next_attempt`, `rounds`, `review_status` and
`findings`, and `max_bot_rounds` when it names its own bot-round limit ([rule 4](#stages)),
and lines starting with `GATE ` (or `Gate:`, either also set as code in backticks)
and `kit:`. A state block that does not parse is shown as unreadable; it never stops the build. A
selection comment's second line is `<!-- autodev:selection -->`, followed by its score table. A
close report is an issue labelled `autodev:close-report` titled `Close report: #N …`. A risk issue
is an open issue labelled `autodev:risk` by a member; the issues it names get the risk mark.

The data keeps no author: no account login reaches `data.json`, and a decision's first line reaches
it without the mentions it holds. The only login in a committed file is that of Copilot's review
bot, which the script and the test fixture name to recognise its reviews for
[ready to merge](#ready-to-merge); [Review rounds](#review-rounds) matches both review bots by their
numeric account ids. The cloud's run list and its private journal are not visible to the page, which
says so.

## What a run reads

`scripts/roadmap_map.py` reads, with the workflow's `GITHUB_TOKEN` (contents, issues, pull
requests and checks: read):

- the open issues, and the issues closed since the roadmap's snapshot date or in the seven days
  before the run, whichever reaches further back;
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
- the newest closed pull requests into `main`, most recently updated first, one page of 30, for
  [Changes](#changes), which takes its merges into `main` from them;
- the last promotion, by a request of its own: the closed pull requests of `dev` into `main`, newest
  first, one page of 5. The list above cannot give it: on 2026-12-26 a sweep over old pull requests
  had pushed #836, the last release, off its page, and the map named no release;
- the repository's issue comments of the last 14 days, newest first, up to ten pages of 100;
- the `autodev:close-report` issues, newest first, one page of 100, and the open `autodev:risk`
  issues, one page of 50;
- for each open pull request toward `dev` that a member opened from a branch of this repository
  and that is not a draft, at most twelve, the self-development ones first and then those updated
  most recently, three requests of one page of 100 each: the check runs on its head
  (`commits/{sha}/check-runs`), its reviews (`pulls/{number}/reviews`) and its review comments
  (`pulls/{number}/comments`). These come before the second visibility check, like the lists, and
  serve the [stack](#the-autodev-stack), [the owner's pull requests](#pull-requests-waiting-for-you),
  [ready to merge](#ready-to-merge) and [Review rounds](#review-rounds) alike;
- [what stops the merge](#what-stops-a-merge) of every open pull request toward `dev`, up to 100, in
  one GraphQL query, asked again while GitHub has not worked one out. It is a `POST`, since GraphQL
  answers no `GET`, and a query, which changes nothing.

The check runs above leave commit statuses out: every check this repository runs is a check run. The
checks in GitHub's answer on the merge are its own summary of a head and include them.

Every list has a page bound, and a run stays within a budget of 80 requests: at every bound it
makes 73: 32 for the repository and the lists, 36 for twelve checked pull requests, three reads
for each, and 5 for what stops the merges. The other 7 stay spare for redirects, which count as
requests; a bound raised past them needs another lowered or a larger budget. The
[Changes](#changes) and [Review rounds](#review-rounds) levels add no request: they are built from
these reads. On 2026-12-26 a run took 62: 25 for the repository and the lists, 36 for twelve pull
requests, and one for the merges of 26, which took 2 seconds and cost 1 of the 1,000 GraphQL points
that GitHub gives the token in an hour. That is as many as before the map read merge states: the
last promotion adds one request, and GitHub's answer on the merge replaced the one that read the
open pull requests again to confirm each head. The token's 1,000 REST requests an hour are for all
builds together, which decides the [events](#deployment) that start one. On 2026-12-24 the repository
had 545 issue comments in the last 14 days and 32 close reports, more than the five pages of
comments and the one page of 30 close reports read until then, and the comments grew by about 90 a
week. The budget
then rose from 64 to 80: ten pages hold 1,000 comments, about five weeks at that growth, and a page
holds 100 close reports. A list cut at its bound is named on the map, and so are a checked pull
request's check runs, reviews or review comments when one page does not hold them all; a head with
more check runs or threads than one page holds is not ready to merge, since what lies past
it is not seen. When more than twelve pull requests could be checked, the map's notes say how many
were not. The token is sent only to `https://api.github.com`, and a redirect is followed only
within it and counts as a request.

## What data.json holds

The page reads `data.json` and nothing else. Its `schema` is 3: in schema 2, a blocked issue was one
with the label `autodev:blocked`, while now what stops the merge of its pull request blocks it too,
which a page of schema 2 would explain by the label. In schema 1, `owner_pulls` held
only the owner's pull requests that were ready to merge, and a page of schema 1 lists each of them
as ready, while schema 2 and later list every one with its `ready`. A page draws only the schema it was
written for: given another, a page already open keeps its last view and its sync chip says the
refresh failed, and a page opened afresh says that `data.json` does not have the shape it reads.
A page of schema 1 still open after a deployment therefore never takes every listed pull request
as ready, nor a later page the list of an older build as none ready.

Besides the roadmap, its waves and issues with their stages, the unplaced issues and the autodev
view the levels above describe, `data.json` holds:

| Field | What it holds |
|---|---|
| `issues.N.rule.url` | The comment that decided rule 4: a state comment, or the pipeline comment of the fallback |
| `issues.N.rule.blocked` | What [stops the merge](#what-stops-a-merge) of the pull request that rule 4 picked: its number, `pull`, and its `reasons` in words; absent when nothing does |
| `issues.N.prs[]` | Each linked pull request, now with `hold` (the pipeline holds it for the owner), `owner_review_url` (the comment that says it waits), `self_development`, `notice` and `merge` (an open one's `state`, `reasons` and `threads`, as in a pull request record; null for any other) |
| `owner_pulls` | [The owner's pull requests](#pull-requests-waiting-for-you), as pull request records |
| `owner.decisions` | The held pull requests (`kind` `pull`, with `number`, `title`, `url`, `why`, `comment`, `issues` and `merge`, the reasons that stop its merge), then the issues on hold (`kind` `issue`, with `number`, `title`, `url`, `why`, `stage` and `wave`) |
| `owner.ready` | The checked pull requests ready to merge, as pull request records |
| `owner.close_reports`, `owner.risks`, `owner.risk_days` | The open close reports, the risk issues opened in the last `risk_days` days, and that number of days, 7 |
| `owner.bot_round_limit` | The bot-round limit [rule 4](#stages) assumes for a state comment that names no `max_bot_rounds`, 3 |
| `owner.count` | Decisions, ready to merge, close reports and risks added up: the count the Map shows |
| `stack` | The self-development pull requests from `dev` upward, as pull request records with their `depth` |
| `autodev.gate` | The newest GATE line: `seven_day`, `five_hour`, `line`, `limit`, `reset`, `stage`, `reported` and `unknown`, with its `text`, `url`, `number` and `when`; null when no comment read has one |
| `autodev.risks[].created_at` | When each risk issue was opened |
| `source.merge_pending` | The open pull requests of which GitHub had not said whether they merge when the build stopped asking; the workflow builds once more while there are any |
| `changes` | The [Changes](#changes) feed: `days` (7), `windows` (1, 3 and 7), `since`, `until` (the build's time), `counts` of each kind over the seven days, `cut`, and `events`, newest first, each with `kind` (`pull_merged`, `pull_opened`, `issue_opened`, `issue_closed`, `close_report`, `risk`, `pipeline`, `state_report` or `decision`), `at`, `number`, `title`, `url` and `pull` (true for a pull request: one the map read, or any other that a comment's own link names), and by kind `base` and `self_development` (pull requests), `draft` (opened ones), `reason` (closed issues), `issue` (close reports), `issues` (risk issues), `status`, `from` and `rounds` (pipeline changes and unverified state reports) or `text` (decisions) |
| `rounds` | A row per open pull request toward `dev` ([Review rounds](#review-rounds)) with `number`, `title`, `url`, `base`, `stacked_on`, `draft`, `self_development`, `autodev`, `read`, `complete`, `why`, `limit` (on a self-development pull request the `max_bot_rounds` its state comment names, else 3; null on any other), `pipeline_rounds` (on a self-development pull request the `rounds` the newest readable state comment of its pipeline names, the count the gate compares with `limit`; null on any other, or when none names it), `count` (the rounds read), `repeat` (`path`, `kind` `file` or `directory`, `rounds`, `findings`, `first` and `last`, or null) and `rounds`, each round with `n`, `head`, `at`, `bots`, `findings` by band (`high`, `medium`, `low` and `unrated`), `total` and `files` (the findings in each file, for the 20 files with the most findings) |

The fields read from a state comment, under `autodev.latest`, `autodev.state` and the `autodev` of
a linked pull request in `issues.N.prs[]`, also have `findings_open`: whether its `findings` list
or count any.

A pull request record has `number`, `title`, `url` (its own page on GitHub, or null), `head`,
`base`, `stacked_on`, `draft`, `self_development`, `stage` and `rule` (what the pull request alone
gives its issue), `hold` and `comment` (the comment that decided rule 4), `autodev`
(`review_status`, `rounds`, `url` and `unreadable` of its newest state comment, or null), `notice`
(`kind` `held` or `conflict`, `url` and `when`, or null), `issues` (the issues it links),
`checked`, `ci`, `bots`, `threads`, `merge`, `ready` and `why`. `ci` counts the check runs on the head as
`success`, `skipped`, `failed`, `cancelled`, `running`, `queued` and `other` (neutral or unknown),
with `total`, `complete` and `read`, and sums them up as a `state`: `unread`, `none`, `failing`,
`pending`, `cancelled`, `other` or `green`. `bots` has `coderabbit` and `copilot`, each true when
that bot finished on the head, false when it did not, and null when its answer was not read.
`threads` has `read`, `total`, `open`, those that nobody has resolved, and `complete`. `merge` has
`reasons`, what [stops the merge](#what-stops-a-merge) in words, and `state`: `clean` without any,
`blocked`, or `unknown` when only something not known stands against it.

## Build it locally

```bash
# From the committed fixture, without a network; the stages there are synthetic.
python3 scripts/roadmap_map.py --fixture tests/fixtures/roadmap_map/github.json --out /tmp/roadmap-site
python3 -m http.server 8000 --directory /tmp/roadmap-site    # then open http://127.0.0.1:8000/
# From the live repository, with a read-only token in GITHUB_TOKEN:
python3 scripts/roadmap_map.py --repo IEZhu/Agents --out /tmp/roadmap-site
```

The script needs only the standard library. `tests/test_roadmap_map.py` covers the parser, the
stage rules with rule 4's hold, what stops a merge with each reason and the pauses on a clock of the
test's own, the last promotion, the trust rule, the For you groups, the owner's pull requests and
the ready-to-merge rule with each way a head falls short of it, the checked pull requests and
their cap, the stack with its held updates, the shapes of the GATE line, the Changes feed with each
kind, its window and the stored choice, the review rounds with each bot's severities and the
repeated path, the request bounds, the page's levels, content policy and theme tokens, and the
workflow; the documentation workflow runs it.

## Deployment

`.github/workflows/roadmap-map.yml` runs on a schedule every 20 minutes, on demand, and on a
push to `main` that changes the roadmap, the script, the page or the workflow. GitHub runs a
schedule, like the events below, only from the default branch's copy of the workflow, so a change
to the workflow takes effect once a promotion of `dev` brings it to `main`.

The build checks out `dev`, so the site has the script, the page and the roadmap of `dev`, and a
merge there shows within one build. What stays `main`'s is the workflow file: a change on `dev` that
needs another permission or another command line has to keep working with `main`'s copy until the
next promotion. A build that fails publishes nothing, and a page that draws wrongly is taken back by
a revert on `dev`. A manual run on another branch builds that branch and deploys nothing.

The schedule is only a fallback, and far slower than its 20 minutes: GitHub starts a scheduled run
hours late or drops it. In the two days to 2026-12-26, 22:00 UTC, it started 8 of the 144 slots, four
to eight hours apart. The other 175 of the 183 builds came from events, and from one build to the
next it took 8 minutes in the median and 138 at the longest. After a push to `dev` it took 4 minutes
in the median, and 39 at the longest, until the page was built again.

| What changes | What starts a build |
|---|---|
| An issue opened, edited, deleted, closed, reopened, labeled or unlabeled | The event itself |
| A pipeline comment created, edited or deleted | The event itself |
| `dev` or `main` moves, a merge included, or a pull request is pushed to | The end of the Documentation run that follows |
| The checks of a pull request | The end of its Documentation run and of its Full suite run |
| CodeRabbit's review, often the last step before a pull request [waits for you](#pull-requests-waiting-for-you) | The success of its check run |
| Any other review, a thread resolved, a pull request closed without a merge, or its title, body or draft state | None: the next build picks it up, the schedule's at the latest |

GitHub runs these events from the default branch's copy of the workflow too, so their runs deploy.
For the last row it has no such event. It starts no workflow for a check run that GitHub Actions
created, so Copilot's review starts none; a review starts one only on the pull request's own merge
ref, from which the deploy job publishes nothing; and a resolved thread starts none at all.

Content checks, Release version and Vulnerability scan check a pull request too and start no build.
On all 34 heads of those two days whose Full suite finished, it ended after every one of them, and
most had ended before Documentation. The busiest hour of those days had 10 builds, about 620 of the
1,000 requests the token has in an hour, and a second build of a run costs as much as the first, so
there is no room for events that change nothing on the page.

A build that still has a merge state [unknown](#what-stops-a-merge) when it stops asking publishes
the page as it is, and its run then builds and publishes once more, a few minutes after the first
time. A shorter schedule would not do that: GitHub's shortest is five minutes, and it starts one slot
in eighteen. It happens once in a run whatever the second build finds, since the builds of later
events wait behind it.

A pipeline comment is one whose body opens with the whole
marker line, as the trust rule above reads it. Any other comment, from a bot or from a reader,
a cancelled Documentation or Full suite run, which a newer one replaced, and any other check run
start a run that builds nothing; that run takes a concurrency group of its own, so it never replaces
a build that waits. The build jobs only read; the deploy jobs alone hold `pages: write` and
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

## Design source

`scripts/templates/roadmap-map/map.css` copies, verbatim, the token blocks (light, and the two
identical dark blocks behind the Auto, Light and Dark switch), the header, chips, tabs, buttons,
the Work map's summary, cards, status mapping, detail panel and responsive rules, and the landing
page's cards and diagram from `src/daemon/flows_ui.html`; `index.html` copies its icon sprite.
Only the rules after the ROADMAP MAP banner are the page's own. When the web UI's tokens change,
copy them again: `tests/test_roadmap_map.py` fails while the token blocks differ.

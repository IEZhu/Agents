# Bot finding classes on merged pull requests, 2026-11-26 to 2026-12-23

**Status:** recorded measurement, read on 2026-12-23 for #891; it is item 2 of the Step 0
baseline of the orchestration research plan (#908). Two forms it found became local checks in
[tests/test_prepush_checks.py](../../tests/test_prepush_checks.py), which the
[test guide](../../tests/README.md#checks-before-a-push) describes. The counts belong to the four
weeks they were read for and are not updated.

## What was read

Everything came from the GitHub REST API, with every page of every list:

- `pulls?state=closed&sort=updated&direction=desc`, kept where `merged_at` is on or after
  2026-11-25T00:00:00Z: 96 pull requests, merged between 2026-11-26 06:02 UTC and 2026-12-23
  17:06 UTC. 92 went into `dev`, 3 were promotions into `main` and 1 went into another autodev
  branch.
- `pulls/<n>/reviews` and `pulls/<n>/comments` of each.

A **finding** here is a review comment by `coderabbitai[bot]` or `Copilot` that is not a reply
(no `in_reply_to_id`). CodeRabbit also lists some findings only in a review body, under "Outside
diff range", "Nitpick", "Minor" or "Additional comments"; 21 review bodies on 18 pull requests
mention such a section, and the findings in them are not counted.

## Rounds

| Measure | Value |
|---|---|
| Bot reviews | 605: Copilot 321, CodeRabbit 284 |
| Heads a bot reviewed, per pull request | median 2, mean 3.4, upper quartile 5, maximum 15 |
| Pull requests with 5 or more reviewed heads | 24 of 96 |
| Pull requests with 10 or more reviewed heads | 6 of 96 |
| Pull requests no bot reviewed | 3 of 96 |

A reviewed head is a distinct `commit_id` among a pull request's bot reviews. The three
promotions into `main`:

| Promotion | Reviewed heads | Bot reviews | Findings |
|---|---|---|---|
| #792 | 2 | Copilot 2 | 4 |
| #821 | 3 | CodeRabbit 12, Copilot 3 | 20 |
| #836 | 6 | CodeRabbit 8, Copilot 5 | 7 |

## Findings

530 findings on 74 pull requests; 22 pull requests drew none. CodeRabbit wrote 299 (62 marked
Major, 237 Minor) and Copilot 231. The median pull request has 2 and the mean is 5.5; the largest
has 56 (#935), and the five largest hold 175, a third of all.

| Where the finding sits | Findings |
|---|---|
| Python source outside `tests/` | 235 |
| Markdown documentation and flows | 124 |
| Content library (`.mdc`) | 71 |
| `tests/` | 41 |
| Workflows | 32 |
| Web assets and other files | 27 |

## Classes that repeat

Every finding's title was read, and the classes below were then counted by reading the matching
bodies. A count marked "at least" comes from a phrase search and is a lower bound.

| Class | Findings | Pull requests | Can the tree decide it? |
|---|---|---|---|
| A compact copy drops a rule of the full text: a persona's compact profile, a skill's `compiled` summary | at least 14 | #736, #814, #979, #1013 | No: it takes a reader to say which rule matters |
| Another place still says what the change replaced: a guide, a docstring, a tool description, the visible path of a link | at least 12 | #744, #762, #767, #775, #792, #800, #842, #909, #912 | Only one form: a link whose label is a path other than its destination (1 finding, #762) |
| A second matcher is looser than the rule it mirrors: a prefix or an unanchored pattern against the source's whole pattern | 8 | #773, #812, #831, #936 | No in general; the two workflow copies are pinned by `tests/test_roadmap_map.py` and `tests/test_workflow_permissions.py` |
| A list read stops at the first page or at a fixed limit | 7 | #811, #821, #832, #980 | No: the reads are broker calls in a flow, a `gh issue list --limit` and loop logic in a script |
| A workflow does not run a test file, or does not start for a file its job depends on | 5 | #748, #773, #792, #850, #935 | Yes for test files (3 findings: #748, #850, #935); not for a source file a test imports, where today's tree has 107 pairs of a path-filtered workflow and a module its tests import that does not start it |
| The pull request description disagrees with the diff | 5 | #741, #759, #862, #934 | No: the description is not in the tree |

These six classes hold about 50 of the 530 findings. The rest are about the behaviour of the
change itself: an input that is not validated, an error path, a race between two writers, a
host-dependent test. No class of those repeats in a form a deterministic check can decide.

## What the local checks cover

`check_test_wiring` and `check_link_labels` in `tests/test_prepush_checks.py` would have caught 4
of the 530 findings (0.8%): the three wiring findings on #748, #850 and #935, and the link label
on #762. Their two classes hold at least 17 findings (3%). The measure for the pull requests
that follow is the share of bot findings in those two forms, against this baseline of 4 in 530.
Two of the four, on #748 and #850, are of a form that cannot recur on a pull request into `dev`
or `main`: both merged before `full-suite.yml` existed (added 2026-12-07), and since then its
`pytest tests/` step collects every test file on every pull request into those two branches. A
pull request into another branch, such as a stacked autodev branch (one in this baseline), starts
no full suite, so there a new test can still run in no step until the pull request is retargeted;
the wiring check reads only the tree and does not report that. The measure therefore rests on the
forms that can still occur: a focused step that leaves out a file its workflow starts for (#935),
a step that names a file its workflow's filter does not start for (the other half of the finding
on #748), a stale link label (#762), and, counted apart because no check decides it, a test that
no step runs on a pull request into a branch other than `dev` or `main`.

That share is small, and the record should be read that way: in these four weeks the bots
repeated classes that need a reader, so a local deterministic check removes few review rounds.
The wiring check also found 26 test files that a path-filtered workflow starts for and does not
run (10 in `shared-runtime.yml`, 16 in `workspace-bindings.yml`); the full suite runs them.
`KNOWN_PARTLY_RUN` in the test module records the six filter patterns they fall under, so the
check fails only for a file that a pattern outside that record matches: a family that is
already partly run takes a new file without a change, and two pull requests that each add one
stay green together. #1128 removed both workflows on 2026-12-26, so the record is empty since then.

## Repeat the measurement

Read the same three endpoints for the new window, keep the bot comments without
`in_reply_to_id`, and count the findings in the three forms the checks decide today: a test file
that a workflow starts for and none of its steps names, a test file that a step names and the
workflow's `paths:` filter does not start for, and a link label that differs from its
destination. For the first form, record two numbers: all its findings, and the subset the check
would report, which leaves out every file of a workflow that runs no pytest, holds a command
the check cannot read or has a `paths:` filter it cannot read, and a file of any other
workflow only when every pattern of its filter that matches the file, a negated one aside, is
recorded in `KNOWN_PARTLY_RUN` (none since #1128); compare
check coverage on the subset.
Count a test that no step runs on a pull request into a branch other than `dev` or `main`
separately as well. The class table above needs the titles read again; the
phrase searches behind the "at least" counts were "still says" with its variants (describes,
states, tells, names, lists, omits, links, points) and "compact profile", "standard tier" and
"`compiled`".

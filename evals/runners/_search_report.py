"""The report of the search evaluation: the same measurement gives the same bytes."""
from __future__ import annotations

from statistics import mean

from evals.metrics.search import METRICS, NOT_A_COPY, Estimate, Judged, old_above_new, shared_words, summarize
from evals.runners import _search_corpus as corpus

TITLES = {"recall_at_5": "recall at 5", "recall_at_10": "recall at 10", "mrr_at_10": "MRR at 10",
          "first_place": "first place", "says_nothing": "says nothing found", "empty": "empty",
          "old_above_new": "old above new", "repeated_in_5": "repeats in 5"}
RANKS = ["recall_at_5", "recall_at_10", "mrr_at_10", "first_place"]


def _cell(found: Estimate | None) -> str:
    return "" if found is None else f"{found.value:.2f} ({found.low:.2f} to {found.high:.2f}), {found.questions}"


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(row) + " |" for row in (head, ["---"] * len(head), *rows)] + [""]


def _metrics_table(summaries: list[tuple[str, dict[str, Estimate]]], metrics: list[str]) -> list[str]:
    """One row per slice that has any of ``metrics``."""
    return _table(["", *(TITLES[metric] for metric in metrics)],
                  [[name, *(_cell(found.get(metric)) for metric in metrics)]
                   for name, found in summaries if any(metric in found for metric in metrics)])


def render(measured, code: str) -> str:
    """The whole report of ``measured`` (``run_search.Run``) for the version of the code named ``code``."""
    stored = {name: corpus.rows(name) for name in corpus.STORES.values()}
    questions = corpus.rows("queries")
    entries = {row["id"]: row for kind in stored.values() for row in kind}
    counts = {name: len(kind) for name, kind in stored.items()}
    lines = [
        "# Search baseline",
        "",
        f"The three searches over stored notes as they are on dev `{code}`, measured on the synthetic data",
        f"`{measured.data}` of `evals/datasets/search`. This command made the report, and the thresholds beside",
        f"the data: `./scripts/eval.sh search --baseline {code}`. `./scripts/eval.sh search` measures again",
        "without writing anything. Both use recorded embeddings, no model and no network.",
        "",
        f"The corpus holds {counts['history']} journal entries, {counts['memory']} memory notes and "
        f"{counts['claims']} claims, in Russian and in English. Each",
        f"of the {len(questions)} questions belongs to one search. A cell holds the mean over questions, its 95 %",
        "Wilson interval and the number of questions, which differs because not every metric applies to every",
        "question: one without an answer has no rank, and one whose answer was never replaced has no old one.",
        "",
        "- **recall at 5, at 10**: the share of questions whose answer is among the first rows.",
        "- **MRR at 10**: the mean of 1 / rank of the answer, 0 below the tenth row.",
        "- **first place**: the answer is the first row.",
        "- **says nothing found**: of the questions without an answer, the share on which the search says so.",
        "- **empty**: of the questions with an answer, the share on which it returns no row. Lower is better.",
        "- **old above new**: of the questions whose answer was replaced, the share on which the old answer",
        "  stands above the new one within ten rows. Lower is better.",
        "- **repeats in 5**: the share of the first five rows that say again what a row above them says.",
        "  Lower is better.",
        "",
    ]
    for search, summary in measured.summaries().items():
        slices = list(summary.items())
        lines += [f"## {search}", "", *_metrics_table(slices, RANKS),
                  *_metrics_table(slices, [metric for metric in METRICS if metric not in RANKS])]
        lines += _replaced(search, measured.cases[search], questions, entries)
        if search == "read_shared_memory":
            lines += _rankers(measured)
    lines += _how_written(questions, entries)
    lines += GATE
    return "\n".join(lines).rstrip() + "\n"


def _replaced(search: str, cases: list[Judged], questions: list[dict], entries: dict[str, dict]) -> list[str]:
    """Replaced answers by whether the new entry names the old one: a search can only act on what it is told."""
    asked = [question for question in questions if question["search"] == search]
    rows = []
    for label, link in (("the new entry names the old one", "supersedes"), ("it does not", "replaces")):
        values = [old_above_new(case) for question, case in zip(asked, cases, strict=True) if question["superseded"]
                  and entries[question["expected"][0]].get(link) in question["superseded"]]
        rows.append([label, str(len(values)), str(int(sum(values)))])
    return _table(["replaced answers", "questions", "old above new"], rows)


def _rankers(measured) -> list[str]:
    named = [("fused, as the tool answers", measured.cases["read_shared_memory"]), *measured.rankers.items()]
    summaries = [(name, summarize(cases)) for name, cases in named]
    return ["This search fuses a ranking by words with one by vectors. The same questions to each of them:", "",
            *_metrics_table([(name, found["all"]) for name, found in summaries], RANKS),
            "And the cross-lingual questions alone:", "",
            *_metrics_table([(name, found["cross-lingual"]) for name, found in summaries], RANKS)]


def _how_written(questions: list[dict], entries: dict[str, dict]) -> list[str]:
    lines = [
        "## How the questions were written", "",
        "One author, a language model, wrote the corpus first and then the questions, knowing the answers. So",
        "the questions may be kinder to a search than those of people who have forgotten the wording, and the",
        "numbers compare versions of a search with each other; they do not predict what its users meet. To ask",
        "for a meaning and not for a string, a paraphrase or cross-lingual question was worded away from its",
        "text. The table gives the share of a question's content words that also stand in the text it looks for;",
        "two words count as the same when their first four letters agree, which rather overstates the share.", ""]
    groups: dict[tuple[str, str, str], list[tuple[str, float]]] = {}
    for question in questions:
        if question["class"] in NOT_A_COPY:
            key = question["search"], question["class"], question["language"]
            groups.setdefault(key, []).append((question["id"], shared_words(question, entries)))
    lines += _table(["search", "class", "language of the question", "questions", "mean share", "largest share"],
                    [[*key, str(len(found)), f"{mean(share for _, share in found):.2f}",
                      f"{max(share for _, share in found):.2f}"] for key, found in groups.items()])
    lines += ["Each question, with its share:", ""]
    for key, found in groups.items():
        lines.append(f"- {', '.join(key)}: " + ", ".join(f"{name} {share:.2f}" for name, share in found))
    return lines + [""]


GATE = [
    "## The gate", "",
    "`tests/test_eval_search.py` repeats this run in the Full suite and compares it with",
    "`evals/datasets/search/thresholds.json`. Over all questions of a search a number may not get worse at all,",
    "since a run has no noise; in a language or a class it may get worse by one question, because a better",
    "search can trade one question for another there. The test also fails when this report is not what a run",
    "writes, so a change that makes a search better records its new numbers, which the next change is held to:",
    "run the command above with the new version's name and commit both files.", "",
    "There is no workflow of its own: `.github/workflows/full-suite.yml` runs every test file on Linux, macOS",
    "and Windows for each pull request, without a paths filter, and the run takes seconds. A second workflow",
    "would measure the same numbers again, and a paths filter could miss a file that a search depends on.", "",
    "## Limits", "",
    "- The corpus is small. A journal with thousands of entries holds more near neighbours than this one.",
    "- The interval describes the choice of questions, not the choice of the corpus or its author.",
    "- `claim_lookup` finds a text only where it stands word for word, so a question in full sentences finds",
    "  nothing there. Its numbers say what that costs, and its answer to a question without an answer is right",
    "  for the same reason.",
]

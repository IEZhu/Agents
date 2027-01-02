"""
Measure the searches over stored notes: read_history, read_shared_memory and claim_lookup.

A run asks the labelled questions of evals/datasets/search to the real search functions over the
synthetic corpus there, with embeddings recorded beforehand: it loads no model and uses no network.
It prints the report and ends with status 1 when a number is worse than thresholds.json allows.

Usage:
    ./scripts/eval.sh search                      # measure, print the report, compare
    ./scripts/eval.sh search --json               # the same numbers as JSON, with every question
    ./scripts/eval.sh search --baseline c364b9a0  # write the report and the thresholds; the argument
                                                  # names the version of the code that was measured
    ./scripts/eval.sh search --record             # embed the texts of the corpus again (loads the model)
    ./scripts/eval.sh search --live               # your own questions against your own stores

--live reads evals/datasets/_search_private.jsonl, which Git ignores: one JSON object per line with
"id", "search" (one of the three names), "query" and "expected" (a list of entry ids, fact ids or
claim keys, empty when there is no answer). It searches the stores of --workspace as the tools do,
on copies of their indexes, and prints only ids, ranks and the state of each index.
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.metrics.search import Answer, Judged, Summary, floors, judged, summarize, verdicts, worse  # noqa: E402
from evals.runners import _recorded_vectors as recorded, _search_corpus as corpus  # noqa: E402
from evals.runners._search_report import render  # noqa: E402

REPORT = REPO_ROOT / "evals" / "reports" / "search_baseline.md"
THRESHOLDS = "thresholds.json"
PRIVATE = REPO_ROOT / "evals" / "datasets" / "_search_private.jsonl"


@dataclass(frozen=True)
class Run:
    """What one run measured: the answer to every question, and each search's numbers."""

    data: str  # the version of the corpus and the questions
    answers: dict[str, Answer]  # by question id
    cases: dict[str, list[Judged]]  # by search
    rankers: dict[str, list[Judged]]  # shared memory's rankings before they are fused

    def summaries(self) -> dict[str, Summary]:
        return {search: summarize(cases) for search, cases in self.cases.items()}

    def verdicts(self) -> dict[str, list[tuple]]:
        """All that the numbers are made of. Neighbours that are both wrong may swap places without a trace
        here, as they can between two processors whose sums differ in the last digit."""
        return {name: [verdicts(case) for case in cases] for name, cases in {**self.cases, **self.rankers}.items()}


def run(searches: Mapping[str, Callable[[corpus.Stores], corpus.Search]] = corpus.SEARCHES, *,
        vectors=None, directory: Path = corpus.DATA) -> Run:
    """Ask every question to the search it belongs to.

    ``searches`` maps a search's name to a factory that gets the stores and returns the function to
    measure. Another search is compared with today's by passing it under the names of the searches
    it would replace: the questions, the metrics and the thresholds stay the same.
    """
    with tempfile.TemporaryDirectory(prefix="search-eval-", ignore_cleanup_errors=True) as root:
        stores = corpus.Stores(Path(root), vectors, directory)
        same = corpus.groups(stores.corpus)
        answers: dict[str, Answer] = {}
        cases: dict[str, list[Judged]] = {}

        def ask(name: str, search: corpus.Search) -> list[tuple[dict, Answer]]:
            asked = [(question, search(question["query"])) for question in stores.questions
                     if question["search"] == name]
            stores.vectors.check()
            return asked

        for name, factory in searches.items():
            asked = ask(name, factory(stores))
            answers.update((question["id"], answer) for question, answer in asked)
            cases[name] = [judged(question, answer, same) for question, answer in asked]
        alone = corpus.memory_rankers(stores) if "read_shared_memory" in searches else {}
        rankers = {kind: [judged(question, answer, same) for question, answer in ask("read_shared_memory", search)]
                   for kind, search in alone.items()}
        return Run(corpus.version(directory), answers, cases, rankers)


# --- thresholds -----------------------------------------------------------------------------------


def thresholds(measured: Run, code: str) -> dict:
    return {"measured_on": code, "data": measured.data,
            "searches": {search: floors(summary) for search, summary in measured.summaries().items()}}


def read_thresholds(directory: Path = corpus.DATA) -> dict:
    return json.loads((directory / THRESHOLDS).read_text(encoding="utf-8"))


def failures(measured: Run, allowed: dict) -> list[str]:
    """Why ``measured`` is worse than ``allowed``, one line per number; empty when it is not."""
    if measured.data != allowed["data"]:
        return [f"the thresholds belong to data {allowed['data']}, and this run measured data {measured.data}: "
                "write both again with --baseline"]
    summaries = measured.summaries()
    return [f"{search}, {problem}" for search, bounds in allowed["searches"].items()
            for problem in worse(summaries.get(search, {}), bounds)]


# --- recording --------------------------------------------------------------------------------------


def record(directory: Path = corpus.DATA, recorder=None) -> int:
    """Embed every text the searches ask for and store the vectors; the number of texts.

    The vectors are written only when their stored form gives every number that the model's own
    vectors gave, so no rank in the report depends on the precision that was given up.
    """
    recorder = recorder or recorded.Recorder()
    full = run(vectors=recorder, directory=directory)
    with tempfile.TemporaryDirectory(prefix="search-eval-") as written:
        recorded.write(Path(written), recorder.vectors)
        kept = recorded.RecordedVectors(recorded.read(Path(written)), lambda text: text)
        stored = run(vectors=kept, directory=directory)
        if full.verdicts() != stored.verdicts():
            raise SystemExit("the stored form of the vectors changes a rank in the report: keep more precision "
                             "(STORED in evals/runners/_recorded_vectors.py)")
        for name in (recorded.VECTORS, recorded.KEYS):
            shutil.copyfile(Path(written) / name, directory / name)
    return len(recorder.vectors)


# --- command line -------------------------------------------------------------------------------------


def as_json(measured: Run) -> dict:
    return {"data": measured.data,
            "searches": {search: {name: {metric: asdict(found) for metric, found in metrics.items()}
                                  for name, metrics in summary.items()}
                         for search, summary in measured.summaries().items()},
            "questions": {question: {"rows": list(answer.rows), "nothing": answer.nothing}
                          for question, answer in measured.answers.items()}}


def _live(path: Path, workspace: Path) -> int:
    from evals.runners import _search_live
    level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # a store's log may quote an entry or name a file
    try:
        found = _search_live.run(path, workspace)
    except Exception as error:  # noqa: BLE001 - its text may quote an entry
        raise SystemExit(f"the live run failed: {type(error).__name__}") from None
    finally:
        logging.disable(level)
    print(json.dumps(found, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_search", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="print the numbers and every answer as JSON")
    mode.add_argument("--baseline", metavar="VERSION", help="write the report and the thresholds of VERSION")
    mode.add_argument("--record", action="store_true", help="embed the corpus again with the default model")
    mode.add_argument("--live", action="store_true", help="ask your own questions to your own stores")
    parser.add_argument("--questions", type=Path, default=PRIVATE, help="the questions of --live")
    parser.add_argument("--workspace", type=Path, default=Path.cwd(), help="the project --live searches")
    args = parser.parse_args(argv)

    if args.live:
        return _live(args.questions, args.workspace)
    if args.record:
        print(f"recorded {record()} texts in {corpus.DATA}")
        return 0
    try:
        measured = run()
    except recorded.MissingVector as error:
        raise SystemExit(str(error)) from None
    if args.baseline:
        text = json.dumps(thresholds(measured, args.baseline), indent=1) + "\n"
        (corpus.DATA / THRESHOLDS).write_text(text, encoding="utf-8", newline="\n")
        REPORT.write_text(render(measured, args.baseline), encoding="utf-8", newline="\n")
        print(f"wrote {REPORT} and {corpus.DATA / THRESHOLDS}")
        return 0
    allowed = read_thresholds()
    print(json.dumps(as_json(measured), ensure_ascii=False, indent=1) if args.json
          else render(measured, allowed["measured_on"]), end="")
    problems = failures(measured, allowed)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())

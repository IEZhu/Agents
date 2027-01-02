# Search evaluation data

An invented corpus and labelled questions for the three searches over stored notes:
`read_history`, `read_shared_memory` and `claim_lookup`. Nothing here comes from a real
journal: the library network, the workshop, every product, file, number and code are made
up, and a likeness to a real one is chance. `./scripts/eval.sh search` measures on it; the
[baseline](../../reports/search_baseline.md) holds the numbers and says how the questions
were written.

| File | One line is |
|---|---|
| `history.jsonl` | a journal entry of one project: `intent`, `action`, `outcome`, `tags`, `files` |
| `memory.jsonl` | a note as a client keeps it, in one or more `places`: `claude-user`, `claude-project`, `claude-other` (another project, which the search must not show) or `codex` |
| `claims.jsonl` | a recorded verdict on a claim |
| `queries.jsonl` | a question to one search |
| `vectors.npy`, `vectors.json` | the recorded embeddings and the SHA-256 of the text of each row, written by `--record` |
| `thresholds.json` | what a run is held to, written by `--baseline` |

Three optional fields connect entries:

- `supersedes`: the older entry that this one replaces, and the entry says so in its store
  (the journal's and the notes' `actuality`, a claim's `supersedes`).
- `replaces`: the same, but the store is not told, as in most real cases. Only the
  evaluation knows.
- `repeats`: the entry that this one says again. Finding either of them counts as finding
  the answer, and both among the first five rows count as a repetition.

A question has:

- `search`: the search it is asked to, and `query`, its text.
- `class`: `paraphrase` (other words, same language), `cross-lingual` (the answer is in the
  other language), `identifier` (a code, a number, a file or a setting), `temporal` (what
  holds now, or what held then) or `no-answer`.
- `language`: `ru` or `en`, the language of the question; for a bare identifier, the half
  of the set it was counted in.
- `expected`: the ids of the entries that answer it, empty for `no-answer`.
- `superseded`: the older answer that must not stand above the expected one.
- `as_of`: the day the answer has to hold for. It is the last day of the corpus for a
  question about today and an earlier one for a question about the past.

The subjects of the three stores do not overlap, so a question to one search has no answer
in the other two stores.

To change the corpus or the questions: edit the files, run
`./scripts/eval.sh search --record`, which loads the embedding model, then
`./scripts/eval.sh search --baseline <version>`, and commit everything together.

# Search baseline

The three searches over stored notes as they are on dev `c364b9a0`, measured on the synthetic data
`81bec09ae5fa` of `evals/datasets/search`. This command made the report, and the thresholds beside
the data: `./scripts/eval.sh search --baseline c364b9a0`. `./scripts/eval.sh search` measures again
without writing anything. Both use recorded embeddings, no model and no network.

The corpus holds 158 journal entries, 64 memory notes and 60 claims, in Russian and in English. Each
of the 212 questions belongs to one search. A cell holds the mean over questions, its 95 %
Wilson interval and the number of questions, which differs because not every metric applies to every
question: one without an answer has no rank, and one whose answer was never replaced has no old one.

- **recall at 5, at 10**: the share of questions whose answer is among the first rows.
- **MRR at 10**: the mean of 1 / rank of the answer, 0 below the tenth row.
- **first place**: the answer is the first row.
- **says nothing found**: of the questions without an answer, the share on which the search says so.
- **empty**: of the questions with an answer, the share on which it returns no row. Lower is better.
- **old above new**: of the questions whose answer was replaced, the share on which the old answer
  stands above the new one within ten rows. Lower is better.
- **repeats in 5**: the share of the first five rows that say again what a row above them says.
  Lower is better.

## read_history

|  | recall at 5 | recall at 10 | MRR at 10 | first place |
| --- | --- | --- | --- | --- |
| all | 0.69 (0.60 to 0.78), 98 | 0.81 (0.72 to 0.87), 98 | 0.54 (0.44 to 0.63), 98 | 0.40 (0.31 to 0.50), 98 |
| ru | 0.57 (0.43 to 0.70), 49 | 0.69 (0.55 to 0.80), 49 | 0.45 (0.32 to 0.59), 49 | 0.35 (0.23 to 0.49), 49 |
| en | 0.82 (0.69 to 0.90), 49 | 0.92 (0.81 to 0.97), 49 | 0.62 (0.48 to 0.75), 49 | 0.45 (0.32 to 0.59), 49 |
| paraphrase | 0.88 (0.73 to 0.95), 34 | 0.91 (0.77 to 0.97), 34 | 0.68 (0.51 to 0.81), 34 | 0.53 (0.37 to 0.69), 34 |
| cross-lingual | 0.40 (0.25 to 0.58), 30 | 0.60 (0.42 to 0.75), 30 | 0.27 (0.14 to 0.45), 30 | 0.13 (0.05 to 0.30), 30 |
| identifier | 0.94 (0.72 to 0.99), 16 | 1.00 (0.81 to 1.00), 16 | 0.81 (0.57 to 0.93), 16 | 0.69 (0.44 to 0.86), 16 |
| temporal | 0.61 (0.39 to 0.80), 18 | 0.78 (0.55 to 0.91), 18 | 0.48 (0.28 to 0.70), 18 | 0.33 (0.16 to 0.56), 18 |

|  | says nothing found | empty | old above new | repeats in 5 |
| --- | --- | --- | --- | --- |
| all | 0.00 (0.00 to 0.22), 14 | 0.00 (0.00 to 0.04), 98 | 0.27 (0.11 to 0.52), 15 | 0.02 (0.01 to 0.07), 112 |
| ru | 0.00 (0.00 to 0.35), 7 | 0.00 (0.00 to 0.07), 49 | 0.33 (0.10 to 0.70), 6 | 0.01 (0.00 to 0.09), 56 |
| en | 0.00 (0.00 to 0.35), 7 | 0.00 (0.00 to 0.07), 49 | 0.22 (0.06 to 0.55), 9 | 0.03 (0.01 to 0.12), 56 |
| paraphrase |  | 0.00 (0.00 to 0.10), 34 |  | 0.02 (0.00 to 0.13), 34 |
| cross-lingual |  | 0.00 (0.00 to 0.11), 30 |  | 0.05 (0.01 to 0.19), 30 |
| identifier |  | 0.00 (0.00 to 0.19), 16 | 0.00 (0.00 to 0.79), 1 | 0.01 (0.00 to 0.21), 16 |
| temporal |  | 0.00 (0.00 to 0.18), 18 | 0.29 (0.12 to 0.55), 14 | 0.02 (0.00 to 0.21), 18 |
| no-answer | 0.00 (0.00 to 0.22), 14 |  |  | 0.00 (0.00 to 0.22), 14 |

| replaced answers | questions | old above new |
| --- | --- | --- |
| the new entry names the old one | 8 | 0 |
| it does not | 7 | 4 |

## read_shared_memory

|  | recall at 5 | recall at 10 | MRR at 10 | first place |
| --- | --- | --- | --- | --- |
| all | 0.57 (0.42 to 0.71), 42 | 0.67 (0.52 to 0.79), 42 | 0.49 (0.35 to 0.64), 42 | 0.40 (0.27 to 0.56), 42 |
| ru | 0.48 (0.28 to 0.68), 21 | 0.67 (0.45 to 0.83), 21 | 0.34 (0.18 to 0.55), 21 | 0.19 (0.08 to 0.40), 21 |
| en | 0.67 (0.45 to 0.83), 21 | 0.67 (0.45 to 0.83), 21 | 0.64 (0.43 to 0.81), 21 | 0.62 (0.41 to 0.79), 21 |
| paraphrase | 0.71 (0.45 to 0.88), 14 | 0.86 (0.60 to 0.96), 14 | 0.56 (0.32 to 0.78), 14 | 0.43 (0.21 to 0.67), 14 |
| cross-lingual | 0.00 (0.00 to 0.24), 12 | 0.17 (0.05 to 0.45), 12 | 0.02 (0.00 to 0.27), 12 | 0.00 (0.00 to 0.24), 12 |
| identifier | 1.00 (0.68 to 1.00), 8 | 1.00 (0.68 to 1.00), 8 | 0.94 (0.60 to 0.99), 8 | 0.88 (0.53 to 0.98), 8 |
| temporal | 0.75 (0.41 to 0.93), 8 | 0.75 (0.41 to 0.93), 8 | 0.62 (0.31 to 0.86), 8 | 0.50 (0.22 to 0.78), 8 |

|  | says nothing found | empty | old above new | repeats in 5 |
| --- | --- | --- | --- | --- |
| all | 0.00 (0.00 to 0.32), 8 | 0.00 (0.00 to 0.08), 42 | 0.20 (0.04 to 0.62), 5 | 0.01 (0.00 to 0.09), 50 |
| ru | 0.00 (0.00 to 0.49), 4 | 0.00 (0.00 to 0.15), 21 | 0.50 (0.09 to 0.91), 2 | 0.01 (0.00 to 0.15), 25 |
| en | 0.00 (0.00 to 0.49), 4 | 0.00 (0.00 to 0.15), 21 | 0.00 (0.00 to 0.56), 3 | 0.01 (0.00 to 0.15), 25 |
| paraphrase |  | 0.00 (0.00 to 0.22), 14 |  | 0.00 (0.00 to 0.22), 14 |
| cross-lingual |  | 0.00 (0.00 to 0.24), 12 |  | 0.00 (0.00 to 0.24), 12 |
| identifier |  | 0.00 (0.00 to 0.32), 8 |  | 0.05 (0.00 to 0.39), 8 |
| temporal |  | 0.00 (0.00 to 0.32), 8 | 0.20 (0.04 to 0.62), 5 | 0.00 (0.00 to 0.32), 8 |
| no-answer | 0.00 (0.00 to 0.32), 8 |  |  | 0.00 (0.00 to 0.32), 8 |

| replaced answers | questions | old above new |
| --- | --- | --- |
| the new entry names the old one | 3 | 0 |
| it does not | 2 | 1 |

This search fuses a ranking by words with one by vectors. The same questions to each of them:

|  | recall at 5 | recall at 10 | MRR at 10 | first place |
| --- | --- | --- | --- | --- |
| fused, as the tool answers | 0.57 (0.42 to 0.71), 42 | 0.67 (0.52 to 0.79), 42 | 0.49 (0.35 to 0.64), 42 | 0.40 (0.27 to 0.56), 42 |
| words alone | 0.52 (0.38 to 0.67), 42 | 0.55 (0.40 to 0.69), 42 | 0.37 (0.24 to 0.52), 42 | 0.26 (0.15 to 0.41), 42 |
| vectors alone | 0.74 (0.59 to 0.85), 42 | 0.83 (0.69 to 0.92), 42 | 0.64 (0.49 to 0.76), 42 | 0.55 (0.40 to 0.69), 42 |

And the cross-lingual questions alone:

|  | recall at 5 | recall at 10 | MRR at 10 | first place |
| --- | --- | --- | --- | --- |
| fused, as the tool answers | 0.00 (0.00 to 0.24), 12 | 0.17 (0.05 to 0.45), 12 | 0.02 (0.00 to 0.27), 12 | 0.00 (0.00 to 0.24), 12 |
| words alone | 0.00 (0.00 to 0.24), 12 | 0.00 (0.00 to 0.24), 12 | 0.00 (0.00 to 0.24), 12 | 0.00 (0.00 to 0.24), 12 |
| vectors alone | 0.42 (0.19 to 0.68), 12 | 0.67 (0.39 to 0.86), 12 | 0.29 (0.11 to 0.57), 12 | 0.17 (0.05 to 0.45), 12 |

## claim_lookup

|  | recall at 5 | recall at 10 | MRR at 10 | first place |
| --- | --- | --- | --- | --- |
| all | 0.32 (0.20 to 0.47), 44 | 0.32 (0.20 to 0.47), 44 | 0.32 (0.20 to 0.47), 44 | 0.32 (0.20 to 0.47), 44 |
| ru | 0.27 (0.13 to 0.48), 22 | 0.27 (0.13 to 0.48), 22 | 0.27 (0.13 to 0.48), 22 | 0.27 (0.13 to 0.48), 22 |
| en | 0.36 (0.20 to 0.57), 22 | 0.36 (0.20 to 0.57), 22 | 0.36 (0.20 to 0.57), 22 | 0.36 (0.20 to 0.57), 22 |
| paraphrase | 0.00 (0.00 to 0.22), 14 | 0.00 (0.00 to 0.22), 14 | 0.00 (0.00 to 0.22), 14 | 0.00 (0.00 to 0.22), 14 |
| cross-lingual | 0.00 (0.00 to 0.24), 12 | 0.00 (0.00 to 0.24), 12 | 0.00 (0.00 to 0.24), 12 | 0.00 (0.00 to 0.24), 12 |
| identifier | 0.90 (0.60 to 0.98), 10 | 0.90 (0.60 to 0.98), 10 | 0.90 (0.60 to 0.98), 10 | 0.90 (0.60 to 0.98), 10 |
| temporal | 0.62 (0.31 to 0.86), 8 | 0.62 (0.31 to 0.86), 8 | 0.62 (0.31 to 0.86), 8 | 0.62 (0.31 to 0.86), 8 |

|  | says nothing found | empty | old above new | repeats in 5 |
| --- | --- | --- | --- | --- |
| all | 1.00 (0.61 to 1.00), 6 | 0.68 (0.53 to 0.80), 44 | 0.00 (0.00 to 0.28), 10 | 0.00 (0.00 to 0.08), 50 |
| ru | 1.00 (0.44 to 1.00), 3 | 0.73 (0.52 to 0.87), 22 | 0.00 (0.00 to 0.43), 5 | 0.00 (0.00 to 0.13), 25 |
| en | 1.00 (0.44 to 1.00), 3 | 0.64 (0.43 to 0.80), 22 | 0.00 (0.00 to 0.43), 5 | 0.01 (0.00 to 0.15), 25 |
| paraphrase |  | 1.00 (0.78 to 1.00), 14 |  | 0.00 (0.00 to 0.22), 14 |
| cross-lingual |  | 1.00 (0.76 to 1.00), 12 |  | 0.00 (0.00 to 0.24), 12 |
| identifier |  | 0.10 (0.02 to 0.40), 10 | 0.00 (0.00 to 0.66), 2 | 0.02 (0.00 to 0.31), 10 |
| temporal |  | 0.38 (0.14 to 0.69), 8 | 0.00 (0.00 to 0.32), 8 | 0.00 (0.00 to 0.32), 8 |
| no-answer | 1.00 (0.61 to 1.00), 6 |  |  | 0.00 (0.00 to 0.39), 6 |

| replaced answers | questions | old above new |
| --- | --- | --- |
| the new entry names the old one | 8 | 0 |
| it does not | 2 | 0 |

## How the questions were written

One author, a language model, wrote the corpus first and then the questions, knowing the answers. So
the questions may be kinder to a search than those of people who have forgotten the wording, and the
numbers compare versions of a search with each other; they do not predict what its users meet. To ask
for a meaning and not for a string, a paraphrase or cross-lingual question was worded away from its
text. The table gives the share of a question's content words that also stand in the text it looks for;
two words count as the same when their first four letters agree, which rather overstates the share.

| search | class | language of the question | questions | mean share | largest share |
| --- | --- | --- | --- | --- | --- |
| read_history | paraphrase | ru | 17 | 0.16 | 0.43 |
| read_history | paraphrase | en | 17 | 0.16 | 0.43 |
| read_history | cross-lingual | ru | 15 | 0.00 | 0.00 |
| read_history | cross-lingual | en | 15 | 0.00 | 0.00 |
| read_shared_memory | paraphrase | ru | 7 | 0.05 | 0.20 |
| read_shared_memory | paraphrase | en | 7 | 0.28 | 0.40 |
| read_shared_memory | cross-lingual | ru | 6 | 0.00 | 0.00 |
| read_shared_memory | cross-lingual | en | 6 | 0.00 | 0.00 |
| claim_lookup | paraphrase | ru | 7 | 0.09 | 0.20 |
| claim_lookup | paraphrase | en | 7 | 0.10 | 0.29 |
| claim_lookup | cross-lingual | ru | 6 | 0.00 | 0.00 |
| claim_lookup | cross-lingual | en | 6 | 0.00 | 0.00 |

Each question, with its share:

- read_history, paraphrase, ru: hq-001 0.33, hq-002 0.14, hq-003 0.20, hq-004 0.00, hq-005 0.14, hq-006 0.00, hq-007 0.43, hq-008 0.17, hq-009 0.20, hq-010 0.00, hq-011 0.20, hq-012 0.33, hq-013 0.17, hq-014 0.00, hq-015 0.17, hq-016 0.00, hq-017 0.25
- read_history, paraphrase, en: hq-018 0.22, hq-019 0.43, hq-020 0.17, hq-021 0.00, hq-022 0.33, hq-023 0.14, hq-024 0.00, hq-025 0.25, hq-026 0.00, hq-027 0.29, hq-028 0.40, hq-029 0.00, hq-030 0.00, hq-031 0.17, hq-032 0.25, hq-033 0.00, hq-034 0.00
- read_history, cross-lingual, ru: hq-035 0.00, hq-036 0.00, hq-037 0.00, hq-038 0.00, hq-039 0.00, hq-040 0.00, hq-041 0.00, hq-042 0.00, hq-043 0.00, hq-044 0.00, hq-045 0.00, hq-046 0.00, hq-047 0.00, hq-048 0.00, hq-049 0.00
- read_history, cross-lingual, en: hq-050 0.00, hq-051 0.00, hq-052 0.00, hq-053 0.00, hq-054 0.00, hq-055 0.00, hq-056 0.00, hq-057 0.00, hq-058 0.00, hq-059 0.00, hq-060 0.00, hq-061 0.00, hq-062 0.00, hq-063 0.00, hq-064 0.00
- read_shared_memory, paraphrase, ru: mq-001 0.00, mq-002 0.00, mq-003 0.17, mq-004 0.20, mq-005 0.00, mq-006 0.00, mq-007 0.00
- read_shared_memory, paraphrase, en: mq-008 0.33, mq-009 0.00, mq-010 0.40, mq-011 0.40, mq-012 0.40, mq-013 0.40, mq-014 0.00
- read_shared_memory, cross-lingual, ru: mq-015 0.00, mq-016 0.00, mq-017 0.00, mq-018 0.00, mq-019 0.00, mq-020 0.00
- read_shared_memory, cross-lingual, en: mq-021 0.00, mq-022 0.00, mq-023 0.00, mq-024 0.00, mq-025 0.00, mq-026 0.00
- claim_lookup, paraphrase, ru: cq-001 0.00, cq-002 0.20, cq-003 0.20, cq-004 0.00, cq-005 0.00, cq-006 0.20, cq-007 0.00
- claim_lookup, paraphrase, en: cq-008 0.25, cq-009 0.00, cq-010 0.29, cq-011 0.00, cq-012 0.00, cq-013 0.00, cq-014 0.17
- claim_lookup, cross-lingual, ru: cq-015 0.00, cq-016 0.00, cq-017 0.00, cq-018 0.00, cq-019 0.00, cq-020 0.00
- claim_lookup, cross-lingual, en: cq-021 0.00, cq-022 0.00, cq-023 0.00, cq-024 0.00, cq-025 0.00, cq-026 0.00

## The gate

`tests/test_eval_search.py` repeats this run in the Full suite and compares it with
`evals/datasets/search/thresholds.json`. Over all questions of a search a number may not get worse at all,
since a run has no noise; in a language or a class it may get worse by one question, because a better
search can trade one question for another there. The test also fails when this report is not what a run
writes, so a change that makes a search better records its new numbers, which the next change is held to:
run the command above with the new version's name and commit both files.

There is no workflow of its own: `.github/workflows/full-suite.yml` runs every test file on Linux, macOS
and Windows for each pull request, without a paths filter, and the run takes seconds. A second workflow
would measure the same numbers again, and a paths filter could miss a file that a search depends on.

## Limits

- The corpus is small. A journal with thousands of entries holds more near neighbours than this one.
- The interval describes the choice of questions, not the choice of the corpus or its author.
- `claim_lookup` finds a text only where it stands word for word, so a question in full sentences finds
  nothing there. Its numbers say what that costs, and its answer to a question without an answer is right
  for the same reason.

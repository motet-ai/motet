# Artifact RAG retrieval evaluation

Measures whether artifact RAG finds the chunk that answers a question: a corpus of documents is indexed the way `core.prepare_artifact_index` indexes an uploaded file (the real preparation selector and chunker, the stack's embedding model, the chunk repository), every question is asked through `ArtifactRagRetriever.retrieve` with the production settings, and the report says whether an answering chunk was in the top 5. Each question is also asked vector-only, so the report shows what the lexical half of hybrid retrieval adds. Nothing calls a model.

| Layer | What runs | Where |
|---|---|---|
| 1, retrieval | Index the corpus plus generated distractors into fresh tenants; ask every question hybrid and vector-only; score | Docker test stack with the embedding server, about a minute |

## Files

| File | What it is |
|---|---|
| `corpus/*.md` | Fourteen documents for one fictional logistics company: eleven the project's own (one an asset register of identifiers that appear once each), one in another project, one in another tenant, one another person's |
| `queries.yaml` | The documents' scopes and 55 questions: `semantic` (paraphrased), `keyword` (an identifier or rare term), `mixed`, `exact_term` (an identifier alone, once in the corpus: only the lexical half can answer), `multilingual` (asked in another language for an English chunk), `isolation` (the answer is only in an out-of-scope document). Each names the chunk that answers it by document and a phrase it contains |
| `corpus.py` | Loads and checks the corpus and questions; generates the distractor documents (templated, seeded) |
| `scoring.py` | Scores a question (first hit on each path, recall@K, MRR, isolation) and summarises a run |
| `layer1.py` | The runner (`python -m tests.evaluation.artifact_rag.layer1`) |
| `test_artifact_rag_eval_layer1.py` | Layer 1 as a pytest gate in the Docker suite |
| `baseline_layer1.json` | The accepted result: date, commit, settings, metrics, every question's ranked chunks on both paths |
| `results/` | Reports of local runs (not committed) |

Shared report helpers are in `tests/evaluation/common.py`; the embedding server check is the memory evaluation's. The unit tests are in `tests/unit/evaluation/test_artifact_rag_eval.py`.

## Run it

The embedding server is in the test stack's `workers` profile:

```bash
docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
```

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) test-runner python -m tests.evaluation.artifact_rag.layer1
```

- `--distractors N` (default 40) sets how many generated documents join the project's corpus; `--seed` their text. `--query ID` (repeatable) runs some questions; `--keep` leaves the run's chunks in Valkey; `--write-baseline` accepts a full run as the new baseline.
- It prints the settings, the metrics against the baseline, a table per category and the failed questions with what came back, and writes `results/layer1-latest.json`.
- It exits 1 when a chunk from outside the asker's scope is returned, a question errors, or recall at 5 (hybrid or vector-only, overall or in a category) falls more than `RECALL_TOLERANCE` below the baseline. The gate is not per question: see Reading the numbers.
- Each run uses fresh tenants (`rageval-<run>` and `rageval-<run>-x`), creates their chunk indexes as the platform would, and drops them at the end.

As a test (CI's `memory-eval` job runs it after the memory evaluation, with `MOTET_MEMORY_EVAL_REQUIRED=1`; without that variable it skips when the embedding server is down):

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps test-runner pytest tests/evaluation/artifact_rag/test_artifact_rag_eval_layer1.py -q -s
```

## What a question checks

A question passes when one of its expected chunks is in the first 5 chunks the production path returned (hybrid: the top 20 vector candidates plus the term index's 20 lexical candidates, fused, cut to 5 and to the token budget), and no chunk from a forbidden or out-of-scope document was returned by either path. Expected chunks are resolved after chunking: every chunk of the named document whose text contains the phrase. A phrase the chunker split across a boundary is an error on that question, not a miss.

Scope follows the repository's filter. A project-scoped question sees every person's artifacts in the project, the other person's document included; the principal-scoped question (`iso_other_principal_prn88`) sees its own. Nothing sees another project's or another tenant's document.

## Reading the numbers

The baseline was recorded on 2026-10-21 with EmbeddingGemma 2 and 40 distractors (131 chunks of 2,000 characters in the project):

| | hybrid | vector-only |
|---|---|---|
| recall@5, all 52 answerable questions | 0.98 | 0.98 |
| recall@5, keyword | 1.00 | 0.94 |
| recall@5, exact term | 1.00 | 1.00 |
| recall@5, semantic | 0.92 | 1.00 |
| recall@5, mixed | 1.00 | 1.00 |
| recall@5, multilingual | 1.00 | 1.00 |
| mrr, all | 0.89 | 0.81 |

Under all-MiniLM-L12-v2 with 1,000-character chunks the same questions (without the multilingual six) gave 0.93 hybrid and 0.80 vector-only at 40 distractors, and 0.91 / 0.70 at 400 distractors (2,115 chunks); with EmbeddingGemma 2 at 400 distractors the exploration measured 1.00 / 0.93. Before the HNSW search width was set (`EF_RUNTIME`, see `embeddings-rag.md`) vector-only recall at 400 distractors was 0.28, which is what "semantic recall falls with corpus size" turned out to be. The six `multilingual` questions ask in German, Spanish, French, Portuguese, Italian and Dutch for chunks written in English.

Two things to know before reading a run:

- **The lexical half is the sealed term index.** `lexical_candidates` asks the project's term index (keyed hashes of the question's terms against posting lists, BM25 before any row is opened) for the chunks that share an informative term with the question, over the whole project and the same way on every run, and the retriever scores those for keywords and phrases after opening their sealed text. At 400 distractors (820 chunks) hybrid recall@5 holds at 0.83 (0.52 with the scan it replaced), keyword at 0.94 (0.44) and exact term at 1.00 (0.50); what falls with corpus size is the vector half (semantic 0.42 at 820 chunks), which is the embedding model's, not the index's.
- **Chunks fit the embedding model's window and carry their headings.** 2,000-character chunks (a few paragraphs, well inside EmbeddingGemma 2's window), each embedded with its section's heading path in front; the vector half's recall rose from 0.52 to 0.80 at 40 distractors with that and the wider candidate set (50). Candidates are fused by reciprocal rank, the lexical rank discounted by term coverage, so a model's cosine scale cannot bury a term-index hit; MRR moved from 0.86 to 0.77 with that fusion (a hit lower in the top 5, which the agent reads whole) and is a tuning item.
- **The vector half moves a little between runs.** Each run's distractor text is the same, but a question near the edge of the top 5 can pass in one run and fail in the next with no change to the code. That is why the gate is on recall at 5 with a tolerance rather than on each question, and why a single question's flip is not a finding.
Raise `--distractors` to see the vector half's limit on a larger corpus; the baseline's distractor count is fixed so runs compare.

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
| `baseline_layer1.<platform>.json` | The accepted result on one embedding platform (`x86_64-int8-x86`: x86 hosts; `aarch64-int8-qnnpack`: ARM, a local stack on Apple silicon): date, commit, settings, metrics, every question's ranked chunks on both paths |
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

- `--distractors N` (default 40) sets how many generated documents join the project's corpus; `--seed` their text. `--query ID` (repeatable) runs some questions; `--keep` leaves the run's chunks in Valkey; `--write-baseline` accepts a full run as the new baseline of the embedding platform it ran on.
- It prints the settings, the metrics against the baseline, a table per category and the failed questions with what came back, and writes `results/layer1-latest.json`.
- It exits 1 when a chunk from outside the asker's scope is returned, a question errors, or recall at 5 (hybrid or vector-only, overall or in a category) falls more than `RECALL_TOLERANCE` below the baseline of the run's embedding platform, or that platform has no baseline. The gate is not per question: see Reading the numbers.
- Each run uses fresh tenants (`rageval-<run>` and `rageval-<run>-x`), creates their chunk indexes as the platform would, and drops them at the end.

As a test (CI's `memory-eval` job runs it after the memory evaluation, with `MOTET_MEMORY_EVAL_REQUIRED=1`; without that variable it skips when the embedding server is down):

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps test-runner pytest tests/evaluation/artifact_rag/test_artifact_rag_eval_layer1.py -q -s
```

## What a question checks

A question passes when one of its expected chunks is in the first 5 chunks the production path returned (hybrid: the top 20 vector candidates plus the term index's 20 lexical candidates, fused, cut to 5 and to the token budget), and no chunk from a forbidden or out-of-scope document was returned by either path. Expected chunks are resolved after chunking: every chunk of the named document whose text contains the phrase. A phrase the chunker split across a boundary is an error on that question, not a miss.

Scope follows the repository's filter. A project-scoped question sees every person's artifacts in the project, the other person's document included; the principal-scoped question (`iso_other_principal_prn88`) sees its own. Nothing sees another project's or another tenant's document.

## Reading the numbers

The embedding server runs the model's text backbone in int8, and int8 arithmetic differs by quantized engine, so the same corpus ranks a little differently on an x86 host and on ARM, and on neither as the float32 model ranks it. A run is therefore compared with the baseline recorded on its own embedding platform: the server's `/healthz` names its `machine` and `text_backbone`, the report records them as `embedding_platform`, and the baseline is `baseline_layer1.<embedding_platform>.json`. A run on a platform with no baseline fails. There is no float32 baseline, because no stack embeds text in float32: a server that reports `float32` is not running what ships.

Recorded on 2026-12-18 (the reports carry the UTC date) with EmbeddingGemma 2 and 40 distractors (131 chunks of 2,000 characters in the project). The x86 baseline's vectors came from an x86 host's own embedding server (AMD EPYC 7413), the ARM one's from the Docker test stack on Apple silicon; float32 is shown for comparison and was measured the same day on Apple silicon:

| recall@5 | x86 hosts (`x86_64-int8-x86`) hybrid / vector-only | ARM (`aarch64-int8-qnnpack`) hybrid / vector-only | float32 hybrid / vector-only |
|---|---|---|---|
| all 52 answerable questions | 0.98 / 0.94 | 0.94 / 0.92 | 0.98 / 0.98 |
| keyword | 1.00 / 0.88 | 1.00 / 0.88 | 1.00 / 0.94 |
| exact term | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| semantic | 0.92 / 0.92 | 0.83 / 0.92 | 0.92 / 1.00 |
| mixed | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| multilingual | 1.00 / 1.00 | 0.83 / 0.83 | 1.00 / 1.00 |
| mrr, all | 0.89 / 0.77 | 0.86 / 0.76 | 0.89 / 0.81 |

Under all-MiniLM-L12-v2 with 1,000-character chunks the same questions (without the multilingual six) gave 0.93 hybrid and 0.80 vector-only at 40 distractors, and 0.91 / 0.70 at 400 distractors (2,115 chunks); with EmbeddingGemma 2 at 400 distractors the exploration measured 1.00 / 0.93. Before the HNSW search width was set (`EF_RUNTIME`, see `embeddings-rag.md`) vector-only recall at 400 distractors was 0.28, which is what "semantic recall falls with corpus size" turned out to be. The six `multilingual` questions ask in German, Spanish, French, Portuguese, Italian and Dutch for chunks written in English.

Two things to know before reading a run:

- **The lexical half is the sealed term index.** `lexical_candidates` asks the project's term index (keyed hashes of the question's terms against posting lists, BM25 before any row is opened) for the chunks that share an informative term with the question, over the whole project and the same way on every run, and the retriever scores those for keywords and phrases after opening their sealed text. At 400 distractors (820 chunks) hybrid recall@5 holds at 0.83 (0.52 with the scan it replaced), keyword at 0.94 (0.44) and exact term at 1.00 (0.50); what falls with corpus size is the vector half (semantic 0.42 at 820 chunks), which is the embedding model's, not the index's.
- **Chunks fit the embedding model's window and carry their headings.** 2,000-character chunks (a few paragraphs, well inside EmbeddingGemma 2's window), each embedded with its section's heading path in front; the vector half's recall rose from 0.52 to 0.80 at 40 distractors with that and the wider candidate set (50). Candidates are fused by reciprocal rank, the lexical rank discounted by term coverage, so a model's cosine scale cannot bury a term-index hit; MRR moved from 0.86 to 0.77 with that fusion (a hit lower in the top 5, which the agent reads whole) and is a tuning item.
- **Runs on one embedding platform repeat exactly; the vector half moves with what computes it.** The distractor text is seeded, and three runs against one server returned the same chunks in the same order for every question. A different quantized engine, or a new version of the libraries under it, moves a question near the edge of the top 5 with no change to Motet's code. That is why there is a baseline per platform, why the gate is on recall at 5 with a tolerance rather than on each question, and why one question's flip after a dependency upgrade is not a finding.
Raise `--distractors` to see the vector half's limit on a larger corpus; the baseline's distractor count is fixed so runs compare.

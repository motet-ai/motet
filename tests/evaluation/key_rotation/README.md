# Key rotation evaluation

Checks that an organization's search answers the same after its key is rotated. It seeds two organizations on the Docker test stack (one holds the files, one the facts and conversations) with everything an emergency rotation moves, asks every question, rotates both keys three times (routine, emergency, emergency again) and asks again after each. The vector transform is orthogonal, so a re-keyed vector lands exactly where the new key puts it: any difference is a failure, not noise.

## What it seeds

| Surface | Seeded as | Asked through |
|---|---|---|
| Files | The artifact RAG corpus and `--distractors` generated documents, chunked, embedded and indexed as `core.prepare_artifact_index` does | `ArtifactRagRetriever.retrieve`, hybrid and vector-only |
| Facts | One person's `--facts` generated facts (`memory/scale.py`) | `MemoryManager.hybrid_retrieve` (the scale scenarios' questions and `--sample` fact texts) |
| Conversations | `--exchanges` generated exchanges, one conversation each; every other conversation gets a search summary and is shelved, so its exchanges are only in `records.kv` | `search_conversations` (live), `search_conversations` with the detailed search (shelved), and the platform's Postgres search alone |

After the last rotation it restores ten shelved conversations and checks that each is found from Valkey.

## Run

The embedding server is in the test stack's `workers` profile:

```bash
docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
```

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= test-runner python -m tests.evaluation.key_rotation.run --facts 1000 --exchanges 300 --distractors 200
```

- Prints one line per rotation: each surface as same/asked, and each tenant's versions, derivation version and seconds; the differing questions under it.
- Writes `results/latest.json` (not committed): counts, timings, every rotation's result and every surface's comparison.
- Prints `baseline:` first, each surface as answered/asked before any rotation, counting the questions about data the run seeded (the scale scenarios' fact questions ask about facts it does not store, and are compared only).
- Exits 1 when a surface answers fewer than nine in ten of those questions before any rotation (nothing to compare), any answer differs, a rotation fails or a restored conversation is not found.
- `--keep` leaves the run's Valkey keys and `records.kv` rows; `--seed-only` stops after seeding (to look at the seeded rows with `--keep`).

`test_key_rotation_eval.py` runs it small (the corpus with no distractors, 40 facts, 20 conversations) as a gate in the Docker suite; it skips when the embedding server is not up, unless `MOTET_MEMORY_EVAL_REQUIRED=1`.

## What it runs in its own process

- The platform's records (the vault rows that hold the key) are in memory for the run; the Valkey keys and `records.kv` rows are the stack's.
- `rotate_tenant_key` runs as the platform worker runs it, with an in-memory record of pending data migrations. The organization has no seats, so releasing them does nothing.
- A seat's calls to the platform for shelved rows run the platform's functions in this process, against the stack's Postgres.
- Every conversation counts as idle (the shelving period is 0), and the per-person limit on detailed searches is lifted.
- The run builds one chunk repository and keeps it, where a command builds its own; it drops the repository's term indexes before each round of questions.

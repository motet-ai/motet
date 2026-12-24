# Evaluations

Evaluations measure behavior as rates against a committed baseline, where tests check one case with pass or fail. Each evaluation has its own folder:

| Folder | What it measures |
|---|---|
| [`memory/`](memory/README.md) | Agent memory: recall across chats, update, forget, isolation, replies never returned as facts, abstention, retrieval latency |
| [`artifact_rag/`](artifact_rag/README.md) | Artifact RAG retrieval: whether the chunk that answers a question is in the top 5, by question kind (semantic, keyword, mixed), hybrid against vector-only, isolation across projects, tenants and people, retrieval latency |
| [`artifact_answers/`](artifact_answers/README.md) | Answers about a person's files, end to end: real turns with real models over generated PDFs, DOCX and XLSX files (a 120-page agreement, a 300-page manual, a scanned note), by scenario kind (needle, phrasing, follow-up, earlier upload, compare, scanned, spreadsheet, a turn that needs no file), with each wrong answer attributed to retrieval or the model, page citations, cost and latency |
| [`long_conversation/`](long_conversation/README.md) | Long conversations, end to end: one conversation of real turns per model past the history budget, probing whether the agent still has its own instructions, follows an early instruction and recalls an early fact, with what the budget cut, prompt tokens and cost each turn |
| [`key_rotation/`](key_rotation/README.md) | Search after an organization's key is rotated: files, facts, live and shelved conversations asked before and after a routine and two emergency rotations, every answer compared (ids in order, scores within 0.001); restored shelved conversations found from Valkey |
| [`tools_search/`](tools_search/README.md) | Tool search: whether the tool that answers an agent's query is in the top 5 of `core.tools_search`, by query kind (intent, name fragment, builtin, multilingual), hybrid against vector-only, under the catalog's embedding model |

## Convention

- **Fixtures as data.** Scenarios or queries live in a checked-in file in the folder, small enough to read by hand.
- **Layer 1, no model.** Drives the retrieval code directly on the Docker test stack (real embedding model, real Valkey Search). Cheap enough to run on every change to the code it covers, as a pytest gate in the Docker suite.
- **Layer 2, a real model.** Real agent turns, sampled and opt-in behind an environment flag, because it spends money. Without the flag it prints its plan and a cost estimate; with it, it prints the model calls and cost it spent.
- **Baselines.** Each layer 1 run writes a JSON report (date, commit, metrics, every case). The accepted report is committed as `baseline_layer1.json` (the artifact RAG evaluation keeps one per embedding platform, `baseline_layer1.<machine>-<text_backbone>.json`); a run prints the difference and fails only on the evaluation's hard rules and on cases that passed in the baseline and fail now.
- **Shared helpers.** `common.py` has the run identity (commit and date), percentiles, report files, the baseline comparison and markdown tables.

Unit tests for the harnesses are under `tests/unit/evaluation/`.

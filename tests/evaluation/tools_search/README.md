# Tool search evaluation

Measures `core.tools_search`: given what an agent asks the catalog for, is a tool that answers in the top 5, and where. The catalog is the shipped builtin tools (described by the real registry) plus about eighty MCP tools written for the evaluation in the shape a real server's listing becomes (`mcp.<server>.<tool>`, description, input schema, inferred capability keywords), across Google Workspace, GitHub, Slack, Jira, Notion, Stripe, HubSpot, Zendesk, Linear, Confluence, a filesystem and a weather server, so the distractors are the kind an installed stack has: many tools per server and several servers with the same verb. The same index then takes 129 agent skills, published the way a bundle deploy writes them: the vendor fixtures (`pdf`, `docx`, `xlsx`, `pptx` and thirteen more), the `skills-demo` example's own skill, and 111 distractor skills written for the evaluation.

| Layer | What runs | Model calls | Where |
|---|---|---|---|
| 1, retrieval | The real publish path (`descriptors_to_items`, `publish_source_snapshot`) into a fresh tenant's discovery index, then `FunctionDiscoveryVectorStore.search_functions` as `core.tools_search` calls it (tools only, keyword-and-vector fusion) and again vector-only. Then the skills are published and every query is asked again as `core.tools_search` answers: tools, then the skill group (`assemble_typed_results`) | None | Docker test stack, about two minutes |
| Skill catalog | For catalog sizes 10 to 129, each skill question (and a sample of tool-only ones) is put to a model with the real prompt catalog of that many skills, and again with the one-line note plus what search returned; the model names the skill it would activate | About 840 small calls, under a dollar | `--collect` on the Docker test stack, then the calls where the provider SDKs are |

## Files

| File | What it is |
|---|---|
| `catalog.py` | The catalog: `builtin_descriptors()` from the real registry, `MCP_TOOLS` and `mcp_descriptors()` for the evaluation's servers, `descriptors()` for both |
| `skills.py` | The skills: `skill_descriptors()` (the publish's `skill` descriptors of the vendor fixtures, `skills-demo` and `FICTION_SKILLS`) and `skill_records()` (the same as `RegisteredSkill`, for the prompt catalog) |
| `queries.yaml` | 77 queries: `intent` (a paraphrased English intent), `name` (a fragment of the tool's name), `builtin` (an intent a Motet builtin answers), `multilingual` (intents in Spanish, German, French, Portuguese, Italian and Dutch against English descriptions), `skill` (24 tasks a skill answers, three of them in Spanish, German and French) and `mixed` (6 tasks a tool and a skill both answer). Each names the tool or tools (`expect`) and skills (`expect_skill`) that answer it |
| `layer1.py` | The runner, the scoring, the gate and the report |
| `person_tools.py` | The per-person case: two people (`PEOPLE`), the tools each one's own MCP servers list beyond the catalog, the questions that should find them (`PERSON_QUERIES`) and their scoring |
| `skill_catalog.py` | The skill catalog run: `--collect` writes the search arm's observations, the default run makes the model calls and reports each size's accuracy per arm |
| `baseline_layer1.json` | The accepted report (committed) |
| `results/layer1-latest.json` | The last run (not committed) |

## Run

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps \
  -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) \
  test-runner python -m tests.evaluation.tools_search.layer1
```

- `--query ID` (repeatable) runs some queries; `--keep` leaves the run's tenant catalog in Valkey; `--write-baseline` accepts the run.
- `MOTET_EVAL_TOOL_MODEL` names the embedding model to publish and search with (default: the stack's catalog model, `MOTET_EMBEDDING_MODEL`). Questions embed under the model's query prompt and entries as documents, as the runtime's store does. `MOTET_EVAL_TOOL_BM25` overrides the store's keyword ratio for a sweep.
- The run creates one tenant (`tooleval-<run>`), publishes the catalog into its index and drops both at the end.

The skill catalog run, in two steps (the test runner image has no provider SDKs, and the host cannot reach the test stack's embedding server):

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= test-runner python -m tests.evaluation.tools_search.skill_catalog --collect
```

```bash
MOTET_TOOL_EVAL_LIVE=1 MOTET_MODEL_REQUEST_TIMEOUT_SECONDS=20 python -m tests.evaluation.tools_search.skill_catalog
```

- The second step needs `MOTET_ANTHROPIC_API_KEY` and `MOTET_OPENAI_API_KEY`; `--model provider:model`, `--size N` and `--arm catalog|search` (all repeatable) narrow it, and `--skill-floor F` assembles the search arm at another floor (the collect keeps the ranked hits, so one collect serves every floor). Without `MOTET_TOOL_EVAL_LIVE=1` it only prints the planned calls.
- A provider request that stalls waits out `MOTET_MODEL_REQUEST_TIMEOUT_SECONDS` before its retry; 20 keeps a stall from costing two minutes.

## What the numbers mean

| Metric | Meaning |
|---|---|
| `recall_at_5` / `recall_at_1` | Queries whose answering tool is in the top 5 / is first, hybrid (as the tool runs) |
| `mrr` | Mean reciprocal rank of the first answering tool, hybrid |
| `vector_only_*` | The same with the keyword half off: the embedding alone |
| `skill_floor_sweep` | Skill recall and noise at each floor in `SKILL_FLOOR_SWEEP`, from the same hits (information, not gated) |
| `recall_at_5_with_skills` / `displaced` | Tool recall at 5 after the skills are published into the same index, and the queries whose tool left the top 5 (skills share the vector pool) |
| `skill_recall` / `skill_recall_at_1` | Skill and mixed queries whose answering skill is in `core.tools_search`'s skill group (up to 3, cut at half the best tool's score) / is its first |
| `skills_shown_without_a_skill_answer` | How many skills the group shows, on average, on a query no skill answers: text the model reads past |
| `person_tools.metrics.person_recall_at_5` / `_at_1` / `person_vector_only_recall_at_5` | Person questions whose added tool is in that person's top 5 / is first / is in the top 5 with the keyword half off. Each case also carries `rank_keyword`, the tool's place with the vector half off: where a word only an added tool has shows its weight |
| `person_tools.metrics.person_leaks` | How many times a person's added tool was in another person's answer to the same question (the whole pool `core.tools_search` is handed). Any leak fails the run |
| `person_tools.metrics.recall_at_5_with_person_tools` / `displaced_by_person_tools` | Tool recall at 5 over the catalog's questions asked again as each person, their side pool beside the catalog, and the questions an added tool pushed out of the top 5 |
| `search_p50_ms` / `_p95_ms` | Wall time of `search_functions` in the Docker runner (embed the query, the KNN, the fusion); reported, not gated |

The gate fails on an errored query, or on `recall_at_5`, `vector_only_recall_at_5`, `recall_at_5_with_skills` or `skill_recall` (overall or in any category) more than `RECALL_TOLERANCE` (0.07) below the baseline. A query near the edge of the top 5 can flip between runs; that is noise, a lost half is not.

The per-person case fails the run on a leak, on an errored person question, and when `recall_at_5_with_person_tools` is more than the tolerance below the same run's `recall_at_5`; `person_recall_at_5` is held to the baseline's once the baseline records it (`--write-baseline` after a full run). It runs between the tools-only pass and the skills pass: each person's added tools are embedded as a worker's listing embeds them (`motet.core.mcp.person_tool_vectors`, under the keyed vector transform with a key of the run's own) and ride that person's searches as the side pool (`PersonToolPool`). It adds four searches per person question and one per catalog question and person.

## Reading the numbers

The baseline was recorded on 2026-10-21 (145 tools, after `core.note` was removed and the memory store and recall descriptions were split) with EmbeddingGemma 2 (the stack's one model; questions under its query prompt), keyword ratio 0.3 (`DEFAULT_BM25_RATIO` in the store):

| | hybrid | vector-only |
|---|---|---|
| recall@5, all 47 queries | 0.98 | 0.96 |
| recall@1, all | 0.85 | 0.74 |
| mrr, all | 0.90 | 0.83 |
| recall@5, intent | 0.95 | 0.95 |
| recall@5, name | 1.00 | 1.00 |
| recall@5, builtin | 1.00 | 0.91 |
| recall@5, multilingual | 1.00 | 1.00 |

How the ratio was chosen: a sweep of the keyword ratio (0.5, 0.3, 0.15, 0) under Gemma with the query prompt, with and without a name boost after the fusion (a doubled score for an exact name, a raised one for word overlap with the name). The ratio 0.3 without a boost led on every headline; 0.5 with the boost gave 0.91 recall@5, 0.66 recall@1 and 0.76 MRR, and the boost lowered every pair it was tried in, since under a model that reads intent a shared generic word is not evidence. The store applies no boost; an exact tool name goes down `core.tools_search`'s lexical path before any ranking. The keyword half still adds a little over the embedding alone (0.98 against 0.96), mostly on builtin intents.

For comparison, under all-MiniLM-L12-v2 with keyword ratio 0.5 and name boosting: recall@5 0.83 hybrid / 0.72 vector-only, intent 0.82, multilingual 0.33; MiniLM missed "tell the team in the ops channel that the deploy is done" (it ranked the admin deploy tools) and four of the six non-English intents. A search costs 160 to 340 ms under Gemma in the Docker runner depending on the runner's load (about 40 ms on a seat host), against 55 ms under MiniLM.

## Skills and the catalog cut-off

Recorded on 2026-10-26 with EmbeddingGemma 2, 146 tools and 129 skills in one index (`baseline_layer1.json`):

| | hybrid | vector-only |
|---|---|---|
| tool recall@5, tools only | 0.96 to 0.98 (between index builds) | 0.96 to 0.98 |
| tool recall@5, with the skills indexed | 0.96 | - |
| skill recall (in the skill group), 30 skill and mixed queries | 0.80 | 0.77 |
| skill first in the group | 0.63 | - |
| skills shown on a question no skill answers | 2.2 | - |

- **Displacement.** Indexing 129 skills moved at most one borderline tool out of the top 5 (`intent_tell_team`, which sits at rank 5 or 6 between index builds). Approximate HNSW makes a few borderline queries flip from build to build; that is noise.
- **What skill search misses.** The misses are format skills (`pptx`, `xlsx`) losing to topical neighbours. "Make a slide deck for the board meeting" ranks `board-update-writer` and `keynote-speaker-notes` above `pptx`, whose description names the file format, not the subject. The pool size did not change it: 60, 120 and 300 gave the same recall.
- **The group's cut.** Skills use the workflows' rule: up to 3, kept at half the best tool's score or above (`GROUP_SCORE_FLOOR_RATIO`). Cap 5 raised recall to 0.83 but showed 2.9 skills of noise. The report's floor sweep:

| floor | skill recall | skills shown without a skill answer |
|---|---|---|
| 0.50 | 0.80 | 2.23 |
| 0.60 | 0.77 | 1.60 |
| 0.70 | 0.77 | 1.06 |
| 0.80 | 0.77 | 0.74 |
| 0.90 | 0.73 | 0.38 |
| 1.00 | 0.67 | 0.30 |

The skill catalog run (2026-10-26; 42 questions per size, 30 with a skill answer and 12 without; about $0.40 for both models). Accuracy counts the right skill, or no skill where none answers. Only a skill name in the turn's list counts as an activation: gpt-4o-mini put the tool it would call (`mcp.slack.post_message`) in the answer on 36 to 43% of search-arm questions, and `core.activate_skill` refuses such a name. Eleven of Haiku's 420 answers came back wrapped twice. Both were rescored from the recorded picks; the runner now scores them this way.

| skills | Haiku 5.5 catalog | Haiku 5.5 search | gpt-4o-mini catalog | gpt-4o-mini search | catalog prompt tokens (Haiku / 4o-mini) |
|---|---|---|---|---|---|
| 10 | 1.00 | 0.93 | 1.00 | 0.90 | 2,165 / 1,094 |
| 20 | 1.00 | 0.93 | 1.00 | 0.90 | 3,333 / 1,858 |
| 40 | 0.98 | 0.88 | 0.98 | 0.86 | 5,945 / 3,569 |
| 80 | 1.00 | 0.88 | 0.90 | 0.81 | 10,923 / 6,791 |
| 129 | 0.95 | 0.83 | 0.83 | 0.79 | 16,873 / 10,654 |

- **Search never beat the catalog.** The search arm is capped by the skill group's recall. Neither model activated a shown skill on a question no skill answers, except Haiku at 129 skills (0.08, as its catalog did).
- **The catalog fails first in the weaker model.** gpt-4o-mini's catalog activated a listed skill on a quarter of the no-skill questions from 80 skills on, and Haiku's on 0.08 at 129.
- **Hence `MOTET_SKILL_CATALOG_MAX_LISTED=40`.** That is the largest tested size where the catalog held for both models (0.98, no false activations), at about 3,500 to 6,000 prompt tokens per turn. Past it the catalog's cost keeps rising and its accuracy falls. Search costs about 1,200 to 2,400 tokens and a tool round trip.
- **The floor, with models.** The search arm run again at floors 0.5, 0.7, 0.8 and 0.9 (`--arm search --skill-floor`): every higher floor lowered both models' accuracy (gpt-4o-mini 0.90 → 0.86 at 10 skills; Haiku 0.88 → 0.86 at 40) and prevented no false activation until 0.9, for 35 to 110 fewer prompt tokens per search. The floor stays 0.5.
- **Search arm assumption.** The model is assumed to have searched with the question's own text; the run measures choosing from what search returns, not writing the query.

## Add a query

Add it to `queries.yaml` with a category from the six, the text the agent would write, and the tools (`expect`, names from `catalog.py`) or skills (`expect_skill`, names from `skills.py`) that answer it: a `skill` query names skills only, a `mixed` query both, the others tools only. The unit test refuses a name the catalogs do not have. Add a tool to `MCP_TOOLS` with a description an MCP server would ship, or a skill to `FICTION_SKILLS` in the Agent Skills style (what it does, then "Use when ..."). Then re-run layer 1 with `--write-baseline`.

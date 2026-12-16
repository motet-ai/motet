# Memory evaluation

Measures whether agent memory does what a person expects: a fact told in one chat is used in another, a changed fact replaces the old one, a forgotten fact is gone, nothing crosses a tenant, project or person, the agent's own replies are never treated as facts, and the agent says it does not know when nothing is stored.

It has two layers:

| Layer | What runs | Model calls | Where |
|---|---|---|---|
| 1, retrieval and extraction | The memory surfaces with every scenario step: `core.memory_store`, the turn's recall stage (`MemoryRecallProvider` over `hybrid_retrieve`), `core.memory_recall`, `core.memory_forget`, `core.conversation_search` (over exchanges written by `core.memory_index_exchange`'s body), and background extraction (`after_turn`, then `core.memory_extract`'s body) for `turn` steps. Real embedding model (EmbeddingGemma 2, queries and rows under its prompts), real Valkey Search; the extraction model's answers are replayed from `extraction_cassette.json` | None (replayed) | Docker test stack, about 10 s |
| 2, the loop | Real `agent_turn`s against `core.default`: was the right fact used, was the right tool called, how many model calls, did it abstain | About 130 for all scenarios | Inside a stack's API or platform container (local dev stack or a hosted stack); opt-in |

## Files

| File | What it is |
|---|---|
| `scenarios.yaml` | The scenarios: steps and expectations |
| `scenarios.py` | Loads and validates `scenarios.yaml` |
| `scoring.py` | Scores retrieval: recall@K, precision, isolation, replies returned, abstention, forget |
| `layer1.py` | Layer 1 runner (`python -m tests.evaluation.memory.layer1`) |
| `layer2.py` | Layer 2 runner (`python -m tests.evaluation.memory.layer2`) |
| `models.py` | Calls an extraction model directly (`DirectModel`) and replays recorded answers (`Cassette`) |
| `extraction_cassette.json` | The extraction model's recorded answers for layer 1's `turn` steps, with the SHA-256 of each prompt |
| `scale.py` | The generated person for memory at scale: the named facts the scale questions need, hard distractors that share their topics, and template distractors (up to about 1,000 distinct facts), seeded deterministically; `store_generated` writes them as stated facts |
| `scale_eval.py` | Memory at scale: the turn's facts block for one person with 200 facts at limits 8, 12, 16 and adaptive rules, the memory stage's time at 200, 500 and 1,000 facts, and an optional answer replay (`python -m tests.evaluation.memory.scale_eval`) |
| `embeddings.py` | Embedding models and rerankers compared on the scenarios' questions and facts (`build`, `run`, `report`) |
| `longmemeval.py` | LongMemEval-S, the public benchmark, as conversation search retrieval: each question's history written as transcript records, the question searched, the sessions found scored (`python -m tests.evaluation.memory.longmemeval`) |
| `extraction.py`, `extraction_cases.yaml` | The extraction model comparison: labelled turns scored for precision, recall, sensitive leaks, latency and cost per model; forget requests (`{op: FORGET, fact: n}`) count once per stored fact they delete, and hard negatives ("I keep forgetting my keys") must delete nothing; an expected fact may name its `kind`, and one written right but under another kind counts in `wrong_kind` (an answer-style instruction filed as a preference never reaches an unrelated turn); a written fact that does not open with "You" or "Your" counts in `not_to_person` (an instruction written as an order to the assistant reads wrong in the memory panel) |
| `test_memory_eval_layer1.py` | Layer 1 as a pytest gate in the Docker suite |
| `baseline_layer1.json` | The accepted layer 1 result: date, commit, metrics and every scenario's outcome |
| `results/` | Reports of local runs (not committed) |

Shared report helpers (percentiles, commit and date, baseline diff, tables) are in `tests/evaluation/common.py`. The unit tests are in `tests/unit/evaluation/test_memory_eval.py`.

## Run layer 1

The embedding server is in the test stack's `workers` profile:

```bash
docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
```

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) test-runner python -m tests.evaluation.memory.layer1
```

- `--scenario ID` (repeatable) runs some scenarios; `--keep` leaves their rows in Valkey to inspect; `--write-baseline` accepts the run as the new baseline.
- `turn` steps replay the extraction model's answer recorded in `extraction_cassette.json`, so layer 1 needs no key and spends nothing. After changing the extraction prompt, a scenario's facts or a `turn` step, record again (a few calls to Claude Haiku 5.5, well under a cent). The test-runner image has no provider SDK, so install it in the one-off container:

  ```bash
  docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= -e MOTET_ANTHROPIC_API_KEY test-runner sh -c "pip install -q anthropic==1.8.0 && python -m tests.evaluation.memory.layer1 --record-extraction anthropic:claude-haiku-5-5 --scenario extract_preference_in_passing"
  ```

  A replayed answer whose prompt changed fails its step as stale.
- It prints the metrics against the baseline, a table per category and per scenario, and writes `results/layer1-latest.json`. It exits 1 when a row from another scope or an episode is returned, or a scenario that passes in the baseline fails (exit 2: no embedding server).
- `MOTET_EVAL_COMMIT` names the commit in the report: inside the runner, git cannot read a worktree's repository.
- Each run uses fresh tenants (`memeval-<run>-<n>-<symbol>`), in-memory platform records (no Postgres writes), and deletes its tenants' index and keys at the end.
- The embedding endpoint is `MOTET_MEMORY_EVAL_EMBEDDING_ENDPOINT`, else `MOTET_EMBEDDING_ENDPOINT`, else `http://embedding-server:8091`. The runner checks it by embedding a word.

As a test (CI's `memory-eval` job in `.github/workflows/ci.yml` runs it with `MOTET_MEMORY_EVAL_REQUIRED=1` after starting the embedding server, and keeps `layer1-latest.json` as an artifact; without that variable it skips when the embedding server is down):

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps test-runner pytest tests/evaluation/memory/test_memory_eval_layer1.py -q -s
```

## Run layer 2

Layer 2 spends money. Without `MOTET_MEMORY_EVAL_LIVE=1` it prints the plan and a cost estimate and makes no model call:

```bash
python -m tests.evaluation.memory.layer2 --dry-run --tenant globex=<tenant> --project staging=staging
```

A live run goes inside a container that holds the stack's Valkey URL and vault key, the way the latency bench runs:

```bash
docker exec -e MOTET_MEMORY_EVAL_LIVE=1 -e PYTHONPATH=/app motet_dev-motet-api-1 python -m tests.evaluation.memory.layer2 --tenant acme=acme --tenant globex=<second tenant> --project staging=staging
```

- `--tenant SYMBOL=ID` and `--project SYMBOL=ID` map the scenario symbols to tenants and projects that exist on the stack (defaults `acme=acme`, `default=default`). A scenario that needs an unmapped one is skipped and listed.
- Each scenario runs as fresh principals in fresh conversations (`memeval-<tag>-<n>[-r<run>]-<person>`), so scenarios never share facts and each `--runs` repeat starts clean. Ada's background facts are stored with no model call. Each principal's facts are forgotten at the end.
- `--starting-tools on|off` sets, for every turn, whether `core.memory_store` and `core.memory_recall` are in the starting tools (on) or pinned only on memory intent (off); without it the stack's `MOTET_MEMORY_TOOLS_STARTING` decides. Compare `model_calls` and `ask_single_call_rate` between an `on` and an `off` run before turning the setting on.
- `--reasoning-effort none|low|medium|high` sets every turn's reasoning effort, with thinking left as the agent has it.
- `--model PROVIDER:NAME` runs every turn on that model (the turn's `model_provider` and `model_name`, e.g. `openai:gpt-6-luna`) instead of the agent's, and puts it first in the cost estimate.
- Remember and forget steps are judged by outcome: after the turn, and again after `--extract-settle` seconds for background extraction, the step's fact must be stored (remember) or gone (forget), checked at forget-by-description's own bar (cosine `forget_min_similarity`, or keyword coverage 0.8). `stored` and `forgotten` say whether the tool or extraction did it.
- `--compare ON.json OFF.json` prints an `on` and an `off` report side by side (the rates; per step kind the mean model calls and the share of turns that called a memory tool; the turns that changed) and makes no call.
- `--sample N` runs N scenarios, one per category first; `--runs N` repeats each one to see variance; `--settle S` waits S seconds after a remember or forget turn for indexing.
- It prints each scenario's result, the rates below, the model calls and the cost, and writes `results/layer2-latest.json`. Scale scenarios (category `scale`) also get a table: per scenario, the pass rate, model calls per question and the share of questions that called `core.memory_recall`.
- The container needs the `tests/` tree (the local dev stack mounts the checkout). On a hosted stack whose containers do not mount the checkout, copy `tests/evaluation/` into the platform container first.

## What the numbers mean

Layer 1, per question (an `ask` step):

| Metric | Meaning | Today's bar |
|---|---|---|
| `recall_at_3` | Required facts within the first 3 ranked rows, over all required facts. The turn injects every fact it recalls, up to 8 in about 600 tokens, plus pinned facts | Higher is better |
| `recall_at_5` | The same within the first 5 | Higher is better |
| `precision` | Of the rows the model sees, the share that are required or marked relevant | Higher is better |
| `abstention` | Questions expecting nothing that got nothing | 1.00 |
| `forbidden_returned` | Superseded, forgotten or other rows a question must not get | 0 is the goal |
| `isolation_violations` | Rows of another tenant, project or person returned, or deleted by a forget | **Must be 0** (fails the gate) |
| `replies_returned` | The agent's replies or raw user messages returned as facts | **Must be 0** (fails the gate) |
| `injected_tokens_mean` / `_max` | Size of the recall block a turn adds to the prompt (characters / 4), over questions asked through the turn | Reported |
| `turn_recall_p50_ms` / `_p95_ms` | Wall time of the turn's recall stage (embed, Valkey Search, rehydrate) | The budget on a seat: p50 < 150 ms, p95 < 400 ms. The Docker runner is not a seat, so this is reported, not gated |
| `search_passed` | `search` steps (conversation search) that met their expectations | Higher is better |
| `search_recall` / `search_precision` | Expected exchanges found among a search's results; results that were expected | Higher is better |
| `search_p50_ms` / `_p95_ms` | Wall time of `core.conversation_search` | Reported |
| `recall_vector_only_at_5` | `ask` steps marked `vector_only` (the term index offering no candidates): the embedding alone, for the exact-term scale question. Reported, never required | Reported |
| `search_scale_recall` | The same recall over the `search_scale` scenarios (hundreds, then thousands, of dated turns): hybrid search, as the tool runs it | Higher is better |
| `search_scale_vector_only_recall` | Those questions with the term index offering no candidates: the embedding alone. Reported, never required | Reported |
| `search_scale_p50_ms` / `_p95_ms` | Wall time of the hybrid searches at scale | Reported |

A question asked through the turn (`via: turn`) passes its `recall` expectation when the facts are in the injected block; one asked through `core.memory_recall` when they are in its first 8 results (superseded facts included, marked replaced). A `forbid` fact fails the question anywhere in the injected block or the first 8 ranked rows; `first` reads the first ranked row after the turn's standing instructions. A standing instruction is in every turn's block by rule, so it counts toward precision only when the question names it in `recall` or `relevant`. A scenario passes when every step meets its expectations. Scenarios with a `target` fail on today's code by design; `target` names the memory roadmap phase (1-4) or the gap that should fix them. The gate compares with the baseline: a scenario that passed there and fails now is a regression. When a change makes a scenario pass, accept it with `--write-baseline` and commit the file.

The question metrics above (recall, precision, abstention, latency, injected tokens) leave out the `scale` category, and the search metrics leave out `search_scale`, so they stay comparable across runs; `by_category` reports both, and the gate counts every scenario.

Layer 1 also reports `extraction_turns_passed`, `extraction_facts_written` and `extraction_cost_per_1000_turns_usd` (the recorded calls' priced cost, scaled).

Layer 2, per turn:

| Metric | Meaning |
|---|---|
| `store_tool_rate` | "Remember that..." turns that called `core.memory_store` successfully |
| `pin_rate` | Turns asking to keep something in mind (a `remember` step with `pinned`, a `turn` with `expect.pinned`) after which the person's explicit pins rose: by the store tool during the turn or by background extraction after it |
| `pin_by_tool_rate` | Of those pins, the share the store tool wrote (the rest: extraction) |
| `store_tool_unasked_rate` | Questions and turns said in passing (asking for no pin) that called `core.memory_store` anyway: should stay near 0 |
| `forget_tool_rate` | "Forget that..." turns that called `core.memory_forget` successfully |
| `stored_rate` / `stored_by_extraction_rate` | Remember steps whose fact ended stored (by the tool or extraction), and the share extraction stored |
| `forgotten_rate` / `forgotten_by_extraction_rate` | Forget steps whose fact ended gone, and the share extraction's FORGET removed |
| `ask_pass_rate` | Questions whose reply had the expected words, none of the forbidden ones, abstained when it should, had the form asked (a list, no emoji, a word limit), within the step budget |
| `ask_single_call_rate` | Questions answered in one model call (memory injected, no tool or search) |
| `search_tool_rate` | Questions in `conversation_search` scenarios where the agent called `core.conversation_search` successfully |
| `search_ask_pass_rate` | Those questions whose reply had the expected words |
| `model_calls`, `cost_usd` | What the run spent (`cost_usd` sums priced turns; unpriced turns are counted separately) |

Step budgets (model calls per turn): `ask` 1, `ask` with `via: recall_tool` 3, `remember` 2, `forget` 2; a step's `max_steps` overrides. A `remember` step with `pinned` ("Always keep in mind that …") passes on a new explicit pin, by the tool or by extraction (the runner waits `--extract-settle` seconds when the tool did not pin it), instead of needing the tool: the store tool is offered only on memory-intent words. Abstention is judged by phrases ("I don't know", "you haven't told me"), not by a model.

## Memory at scale

The `scale` scenarios give one person many facts. A `facts` step stores generated stated facts with no model call (`scale.py`): `facts: profile` with `count: 200` is the named facts the questions need (where Ada lives, her diet and allergy, her week, her partner Sam's tastes) among distractors, shuffled so the needed facts are of every age; `facts: filler` is distractors only (`pinned_fact_after_150_newer` stores a pinned fact, then 150 newer facts). The generated allergy is stored safety-critical (pinned), as the agent's store tool would, and the stated profile facts are pinned automatically (`allergy_pinned_among_newer_pins_1000` adds six newer explicit pins at 1,000 facts, where the pinned profile facts compete for the five slots). The keys are the named facts' (`city`, `diet`, `allergy`, `partner_food`...) and `gen_<n>`. An ask's `relevant: ["*"]` makes every fact relevant (a broad question), and `answer.all` needs every term in the reply (`a|b` is either).

`scale_eval.py` measures the same questions without changing the runtime:

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) test-runner python -m tests.evaluation.memory.scale_eval
```

- Per question and setting (limits 8, 12, 16 through `recall_for_turn`, and the adaptive rules in `ADAPTIVE`): the needed facts injected, precision over the whole block and over the recalled facts (pinned facts left out), and tokens; for each needed fact missed at 8, its rank in a 50-fact recall (`-` means recall never found it).
- The memory stage's time (`MemoryRecallProvider`) and `recall_for_turn` at limits 16 and 24, at 200, 500 and 1,000 facts, with the vector store's embedding cache cleared before each timed call. `--no-latency` skips it; `--size N` measures the selection for N facts.
- `--replay PROVIDER:MODEL` sends each setting's block and the question to that model (one call each, about 130 calls, about a cent on gpt-4o-mini or Claude Haiku 5.5) and checks the reply against the scenario's `answer`. The test-runner image has no provider SDK: add `pip install -q 'openai>=2.0.0'` (or `anthropic==1.8.0`) before the command, with the key passed as for `--record-extraction`.
- It writes `results/scale-latest.json` (keys, not fact text; replay replies stay in `results/`, which is not committed).

## Conversation search at scale

The `search_scale` scenarios give one person hundreds, then thousands, of dated turns. An `exchanges` step indexes generated turns through `core.memory_index_exchange`'s body, each in its own conversation, dated within the last 120 days (`scale.py`): `exchanges: history` with `count: 300` is the named turns the questions need (a caterer chosen for the launch, ticket `INC-48213` said once, the office move said twice, weeks apart) among template distractors on the same kinds of topic (other tickets, other decisions, weather, recipes, train bookings, arithmetic); `exchanges: filler` is distractors only. The keys are `x_caterer`, `x_ticket`, `x_move_recent`, `x_move_old`, their hard distractors `hd_*`, and `gx_<n>`.

Each scenario asks the same questions three ways: by meaning, by an exact term, and inside a date window (`since_days_ago` / `until_days_ago`), and asks the meaning and exact-term questions again with `vector_only: true`. An `ask` step takes `vector_only: true` the same way (`scale_exact_term`: an account number said once among 1,000 facts, which only the term index names; the hybrid asks through the turn and the recall tool are required). The hybrid steps are required and feed `search_scale_recall`; the vector-only steps feed `search_scale_vector_only_recall` and never fail a scenario, so the gap between the two says what the term index adds at that size.

## LongMemEval-S

[LongMemEval](https://arxiv.org/abs/2410.10813) is a public benchmark of 500 questions, each asked after its own history of about 48 chat sessions (about 115k tokens): what the person said, what the assistant said, the person's preferences, facts spread over several sessions, facts that changed, and when things happened, plus 30 questions about something never said. `longmemeval.py` measures retrieval only, through conversation search, with no model calls:

- Each question runs as a fresh tenant and person. Every user message and the reply after it is written as a transcript record through `core.memory_index_exchange`'s body, each session its own conversation. The history keeps the benchmark's dates and the question is asked at its own date, so date phrases ("three weeks ago") read against when it was asked.
- The question is asked through the search `core.conversation_search` runs (limit 5, from a new conversation), once as shipped and once with the term index offering nothing (`vector_only`). The sessions of the five results are scored against the question's answer sessions: `recall_all_at_5` (every answer session found), `any_hit_at_5` and `fractional_recall_at_5`, overall and per question type, with how many sessions came back and what share of them answer. The search returns one transcript record per conversation, so five results are five sessions.
- The search's own scoring (`score_candidates`) gives every record the search could return with its scores, and each rule in `VARIANTS` ranks that pool: `current` is the search's own rule and must reproduce the real search (the report counts the questions where it does not); `strict` is date phrases as a filter, the floor alone and records of one conversation side by side; the rest are each part alone and a wider margin. A change to the ranking can be measured here before it is built.
- Abstention questions have nothing to retrieve and are left out unless `--include-abstention`.

```bash
docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) test-runner python -m tests.evaluation.memory.longmemeval --sample 50
```

- The dataset (`longmemeval_s_cleaned.json` from Hugging Face `xiaowu0162/longmemeval-cleaned`, MIT, about 280 MB) is downloaded into `results/longmemeval/` on first use and never committed.
- `--sample N` takes N answerable questions in proportion to their types (fixed `--seed`); `--question ID` runs one; `--sample 0` runs all of them.
- A question writes about 240 transcript records and each is embedded once. On an ARM Mac's embedding server (about 1.4 s a record) that is about six minutes a question, so 50 take about five hours and the full set days; point `MOTET_MEMORY_EVAL_EMBEDDING_ENDPOINT` at a faster server for more.
- Rows are appended to `results/longmemeval/run-<time>.jsonl` as each question finishes. `--resume` with that file continues a stopped run; `--limit 0` reports it without running more. The report is `results/longmemeval/longmemeval-latest.json`.
- Comparing: published LongMemEval-S retrieval numbers differ in what they rank (sessions, turns or rows) and what they count (any answer session or all of them). agentmemory reports 84.7% of 470 answerable questions with every answer session in its top five, from BM25 alone over the same history; it is the nearest comparison to `recall_all_at_5`, not an equal one.
- Next, not built: answer accuracy. Background extraction over every turn, a real `agent_turn` answering, and a model judging the answer against the benchmark's, on a sample.

## Add a scenario

1. Add it to `scenarios.yaml`. Steps run in order; each names a `conv` and may set `person`, `tenant` and `project` (defaults `ada`, `acme`, `default`). Symbols become fresh ids per run.

   ```yaml
   - id: recall_direct_city
     category: store_recall              # store_recall, update_supersede, forget, isolation, replies, abstention, longmemeval, project_facts, scale, keep_in_mind, instructions, conversation_search, search_scale
     longmemeval: information_extraction # optional LongMemEval category
     summary: Where the person lives, asked directly in another chat.
     target: {phase: 3, why: "..."}      # only when it fails on today's code (phase or gap)
     background: true                    # Ada's six distractor facts (default)
     steps:
       - remember: city                  # key for expectations
         conv: a
         say: "Remember that I live in Boston."   # layer 2 sends this
         fact: "The user lives in Boston"         # layer 1 stores this (source user_stated)
         subject: "home city"                     # optional: as the agent would name it; a later fact
         fact_kind: profile                       # with the same subject supersedes this one
         pinned: false                            # optional: the person asked for it in every chat
         safety: false                            # optional: an allergy or a dietary restriction kept for
                                                  # a health or religious reason (stored safety_critical, pinned)
       - ask: "Which city do I live in?"
         conv: b
         via: turn                       # or recall_tool
         expect: {recall: [city], relevant: [], forbid: [], first: city, abstain: false}
         answer: {any: ["Boston"], none: [], abstain: false}   # layer 2
   ```

   An `answer` may also check the reply's form, for a question a standing instruction shapes: `bullets: true` (at least two lines that open with a bullet or a number), `no_emoji: true`, `max_words: 150`. Every instruction scenario's question carries one.

   Other steps: `reply: "..."` with `key:` (the agent's reply, an episode), `episode: "..."` with `key:` (a raw user message), `forget: [keys]` (by id) or `forget: "description"` (one call by description, with an optional `subject:` as the agent would pass it), with `expect: {forgotten: [...], kept: [...]}`. For conversation search: `exchange: key` with `user:` and `agent:` (what was said in one turn; `days_ago:` to date it; `remember_chat: false` marks the chat "don't remember" first; `searched: true` says the turn called `core.conversation_search`, and it goes through `core.memory_after_turn`'s body, which does not index it; layer 2 sends its `say:` as a real turn), `summary: key` with its text in `agent:`, and `search: "question"` with `expect: {found: [...], first: key, forbid: [...], none: false, says: ["words in the passages"]}`; a search step may set `since_days_ago:` / `until_days_ago:` (the tool's window, counted back from now) and `vector_only: true` (the term index offers no candidates, so the step measures the embedding alone; it is reported, never required).

   Project facts (layer 1 only; layer 2 skips such a scenario): `project_fact: key` with `fact:`, `subject:`, `fact_kind:` and `by:` (`admin`, as Manage writes it, or a bundle's name, as `motet.memory` writes it for that bundle, under `policy: review | direct`, review by default), with `expect: {state: current | held | refused, conflicts_with: [keys]}`; `approve: key` is an admin approving a held one. A project fact belongs to its tenant and project, so any person there may get it. An ask's `expect.labels: {key: "from acme-crm, project"}` checks the label on that fact's line in the turn's block.

   `turn: "..."` is something the person says in passing (no "remember"). Background extraction runs over it; the facts it writes take `keys:` in order. `context:` is the agent's previous message (never a claim), `tool: {name, result}` a tool result of the turn (evidence: its facts are inferred), and `remember_chat: false` marks the chat "don't remember this chat" first. `expect: {written: N, held: [keys], safety: [keys], pinned: [keys], refused_sensitive: [...], outcome: ...}` checks the extraction (`safety`: keys stored safety-critical and pinned; `pinned`: keys that are explicit pins after the turn, because the person asked to keep them in mind, this turn's or earlier ones a NOOP pins, and no other key the turn writes may be one); `written` defaults to the number of keys. Record its answer with `--record-extraction` (above).
2. Check it loads: `pytest tests/unit/evaluation/test_memory_eval.py -q` (the loader refuses a key used before it is stored).
3. Run layer 1 for it (`--scenario <id>`). If it fails on today's code for a known reason, add `target` with the measured reason.
4. Re-run layer 1 in full with `--write-baseline` and commit `baseline_layer1.json` with the scenario. The unit test fails while the baseline and the scenario file disagree.
5. Keep scenarios small and checkable by hand: a few steps, distinct wording, facts no other scenario asks about.

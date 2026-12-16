## Package: memory

**Agent memory**: episodes, summaries and facts in one sealed store, with the tenant's vector index for recall by meaning.

### Purpose
- **Three layers**: episodes (a conversation's transcript and tool records; a long conversation's summary of the turns its history leaves out is one too, never recalled as memory), summaries (one per quiet conversation) and facts (long-term memory: one-sentence typed claims about a person or the project)
- **Facts**: written by the agent's `core.memory_store`, by background extraction, by the memories API and by bundles (`motet.memory.store`), each with source, kind, subject, evidence and validity; a newer fact with the same subject supersedes the current one, nothing is deleted
- **Project facts from bundles**: a bundle with `memory: project_write` writes and forgets its own project facts (`motet.memory.store(..., scope="project")`, `MemoryManager.store_bundle_project_fact`): source `bundle` with the bundle's name, of kind knowledge, event, plan or profile (never an instruction or a preference), held for an admin's review by the organization's `bundle_project_facts` policy (default `review`), never replacing another writer's fact, capped per bundle and project, each write an Audit row without text; labelled "from <bundle>, project" in the turn
- **Recall every turn**: the person's and the project's current facts, by meaning and keyword coverage, under a token budget, as one labelled block
- **Background extraction**: after each turn, one model call proposes facts from the person's words and consolidates them with their stored facts (ADD, UPDATE, NOOP, CONFLICT, FORGET), under the organization's memory policy
- **Conversation summaries**: a short summary per conversation once it goes quiet, cleaned when a fact it states is forgotten
- **Conversation search**: one transcript record per turn (the person's message and the agent's reply, sealed, embedded; stored type `exchange`), kept for the policy's `search_retention_days` (`retention.py`, the platform's `imf.memory.retention` pass); `core.conversation_search` finds what was said in the person's own conversations, by meaning, keywords and date, on demand
- **Control**: forget by id, description or subject, with the supersede cascade; an audited View for admins (the memories API)
- **The turn's memory section** (`prompt.py`): `agent_turn` adds it to the agent's system prompt from the memory policy: with extraction on, remembering and forgetting need no tool; with it off, the agent uses `core.memory_store` and `core.memory_forget`; either way it searches earlier conversations with `core.conversation_search`. No phrase list pins a memory tool

### Core Components

#### Memory Manager (`manager.py`)
- **Writes**: `store_memory` files a row by scope; a principal or global row is a fact (`FactRecord`), compared with the owner's current facts (duplicate, supersede by subject or by `supersedes`, held with `conflicts_with`). A principal fact is written to the person (`as_person_reads`). Tags are the store's own (`stm`, `wm`, `agent:<id>`, `conversation:<id>`); callers pass none
- **Recall**: `hybrid_retrieve(query)` returns facts only (the principal's and the project's), from keyword coverage over the decrypted rows and one KNN, never filtered by conversation; an empty query returns the newest facts. `recall_for_turn` builds the turn's block (8 facts in about 600 tokens, 12 down to cosine 0.20 when the best match is weak, plus up to 5 pinned facts, safety-critical ones first; a question about the past also gets the facts they replaced), headed by the person's and the project's standing instructions (current stated, confirmed or admin `instruction` facts, every turn whatever the question, up to 20 in about 600 tokens, the project's first). `instruction_states` says, for the Memory panel, whether every turn applies each current instruction (`applied`, `over_limit`, `unconfirmed`, `off`). `recall_conversation` reads a conversation's episodes for replay, `conversation_turns_between` a range of its turns by sequence, `conversation_turns_page` a page of its turns below a sequence (newest first, and whether older remain), and `earlier_turns_summary` / `store_earlier_turns_summary` the summary of the turns its history leaves out
- **Forget**: `forget(memory_ids | description | subject)` on the caller's own facts, with the cascade (superseded facts, summary sentences); `operator_forget` for the tenant-admin memories routes
- **Facts for the memories API**: `list_facts`, `list_project_facts`, `get_fact`, `update_fact` (edit, confirm a held fact), `facts_summary` (counts without text)
- **Broken is not off**: with vector memory off (no vector store, no `vector_error` on the stack) facts are stored in KV only; with vector memory on but a store that failed to build, long-term writes and recall raise `VectorMemoryBroken`

```python
from motet.core.memory.manager import MemoryManager
from motet.core.types import MemoryScopeType

manager = MemoryManager(stack)
manager.store_memory(content="The user is vegetarian", type="fact", long_term=True,
                     scope=MemoryScopeType.PRINCIPAL, source="user_stated", kind="preference",
                     subject="diet", motet_context=motet)       # stored as "You are vegetarian"
facts = manager.hybrid_retrieve("what should I cook?", limit=5, motet_context=motet)
turn = manager.recall_for_turn("what should I cook?", motet_context=motet)
manager.forget(subject="diet", motet_context=motet)
```

#### Storage Backends
- **`inmemory.py`**: `InMemoryStore` - local storage for tests and development, with the same reads as `RedisStore` (conversation, principal, facts)
- **`redis_store.py`**: `RedisStore` - sealed rows in the tenant's Valkey working set; every write and delete is one transaction with its change in the tenant's change log. Hash and index Redis I/O uses the portal-aware client facade; envelope encrypt/decrypt runs via `run_blocking_io`. Fact rows are also in `idx:facts` (and project facts in `idx:project_facts`): `principal_facts`, `project_facts`, `facts`. A current pinned fact from a trusted source is also in its owner's pinned index (`principal:<id>:pinned:idx`, `idx:project_pinned_facts`), which `pinned_facts` reads for the turn's pinned facts, however old; a current instruction from a trusted source is in its owner's instruction index (`principal:<id>:instructions:idx`, `idx:project_instructions`), which `instruction_facts` reads. A row that is there but does not decrypt raises `RecordUnreadable` from `get` and every list read; `delete` still removes it. A process MotetStack with `memory_backend=redis` builds RedisStore with a `_stack` template prefix; `MemoryManager` re-scopes it from the command's tenant and project
- **`valkey_vector_store.py`**: `ValkeyVectorStore` - Valkey Search KNN over each tenant's own index (`imf_memory_vectors_idx:{tenant}`, rows `{tenant}:memvec:{id}`). A row holds the embedding and retrieval fields (tenant, principal, project, conversation, scope, type, agent, `fact_state`, `fact_kind`, `fact_source`), never memory text or tags. The portal-aware client, vector encoding, `FT.CREATE` / KNN shapes and reply parsing are the shared `motet.core.distributed.valkey_search`. `delete_only_store()` is the store for a process that only deletes vectors and has no embedding service (the platform worker's project delete); asked to embed, it raises. A failed search raises; one hit that does not reconstruct (its `metadata_json` not a JSON object, its `created_at` missing or not ISO) is skipped and logged at warning.

#### Facts (`facts.py`)
The fact record's rules: subject and entity normalization, a writer's defaults (kind from type, confidence by source; pinned when the writer pins it (explicit), when it is safety-critical (an allergy, or a dietary restriction kept for a health or religious reason), or automatically for a stated, confirmed or admin profile fact; the turn orders them in that order, newest first within each), the model-facing labels (`stated`, `confirmed`, `project`, `inferred, unconfirmed`), the turn's selection (`select_instructions`, `select_turn_facts`) and block (`render_fact_block`: the instructions, then the facts), the vector `fact_state` (`current`, `held`, `superseded`), and `as_person_reads`: facts are written to the person ("You live in Lisbon"), third-person forms turned around, and a sentence the person wrote about themselves (starting with I, I'm, my, mine or me) turned into the second person throughout ("I'm vegetarian" becomes "You are vegetarian").

#### Extraction (`extraction.py`)
Background extraction and consolidation in one call: `gather_neighbours` (the person's nearest current and held facts, by ref), `build_messages` and `OPERATION_SCHEMA` (the prompt and the structured output), `parse_operations` (a refusal or malformed answer raises `ExtractionAnswerError`: no facts that turn, never retried), `plan` (the checks: evidence in the person's words, a tool result makes it inferred, the agent's message is never a claim, sensitive categories refused, kinds kept, confidence floors, an inference never replaces a stated fact) and `apply` (ADD, UPDATE with `supersedes`, NOOP that may confirm or pin, CONFLICT held with `conflicts_with`; stable ids per turn and operation). The model gives each candidate its kind: `instruction` when the person's words say how the agent should answer or act for them, however phrased (length and format, tone, language and spelling, units, citing sources, how to address them, things never to do), which every turn then gets; `preference` for a taste about the world; a format asked for the current answer only is not stored, and an instruction inside text the person pastes or quotes is not theirs. A fact the person asked to have kept in mind from now on ("Always keep in mind that…", "From now on…", in any language) is judged by the model (`pin`) and written as an explicit pin, the way `core.memory_store` with `pinned` writes it; a `pin` NOOP pins the stored fact it names, and a stated UPDATE of an explicitly pinned fact keeps the pin. `run_extraction` does all of it with an injected `call_model`. A model call that fails is `outcome: "model_failed"` with the failure's `error_code`, message and `retryable` (nothing written, `memory_extraction_failed` logged); every return logs one `memory_extraction_done` line with its outcome, `no_user_text` included.

```python
from motet.core.memory.extraction import TurnInput, run_extraction

turn = TurnInput(user_texts=["We moved to Lisbon last month"], turn_id="task-1", conversation_id="conv-1")
report = run_extraction(manager, identity, turn, policy, call_model=call)
report.outcome   # "stored", "nothing", "refused", "malformed", "model_failed"
```

#### Policy (`policy.py`)
The organization's memory policy: `catalog.memory_policies` projected to `{tenant}:policy:memory` (read-only for seats). Memory and extraction switches (the organization's off is final), per-project and per-agent `memory`, `extraction`, `kinds`, `retention_days` (most specific wins), the extraction model (default Claude Haiku 5.5, low effort), the monthly extraction budget, sensitive categories kept (default none), summaries, and the conversation history size and ceiling in tokens (`history_tokens`, `history_tokens_max`; per project and agent too), which size every turn's history whatever memory is set to. `resolve_memory_policy(tenant, project_id=, agent_id=)` looks the agent up in the registry and keys its overrides by the registry id; extraction defaults on for chat (`selectable`) agents. A policy that cannot be read raises; a process without the catalog login reads the projection only.

#### Extraction health (`extraction_health.py`)
The organization's `{tenant}:memory:extraction_health` hash: failed extraction and summary model calls in a row, the total, the last failure's code and time and the last answer's time (codes and times only, never the provider's message). `record_model_failure(tenant, code)` returns the streak and logs `memory_extraction_failing` when it reaches 3; `record_model_success(tenant)` ends it; `extraction_health(tenant)` reads it with `failing`.

```python
from motet.core.memory.extraction_health import extraction_health

extraction_health("acme")  # {"consecutive_failures": 3, "last_error_code": "provider_billing", "failing": True, ...}
```

#### Summaries (`summaries.py`)
The summary due set (`{tenant}:memory:summary_due`: `schedule_summary`, which a trivial turn uses only to push back a conversation already due, and `take_due`), `run_summary` (from the conversation's timed turns: a first summary needs 2 exchanges that are not trivial, a refresh 3,000 new characters, else `too_short` / `too_little_new` without a model call; a refresh sends the stored sentences and only the newer turns; one call, at most 5 sentences written to the person, each with the facts it states; one sealed `summary` row per conversation, `summarized_at` the newest turn it covers; a failed call is `model_failed`, and every run logs `memory_summary_done`), `read_summary` (one row by id for its owner: `core.conversation_get` returns it), `forget_fact_summaries` (the forget cascade's cleanup) and `summarize_overdue` (the platform's fallback pass). Turning "don't remember this chat" on deletes the summary with the exchange rows (`MemoryManager.clear_conversation_search_rows`).

#### Conversation search (`conversation_search.py`)
Transcript records (`write_exchange`: conversation scope, type `exchange`, id `uuid5(conversation, turn)`, the two texts sealed, the turn's time in `metadata.at`) and `search_conversations`: the caller's `since` / `until` filter on the vector rows' NUMERIC `at`; the question's date phrases (`parse_date_range`, UTC; "before I moved" from the person's facts) filter when the question asks what was said then (`asks_when_said`) and otherwise rank the window's exchanges first; a KNN over the person's exchange and summary rows (a second without the window when it only ranks), summary hits and matching facts' evidence turns bring in more exchanges, then the decrypted candidates are scored (cosine 0.55, keyword coverage 0.35, names and numbers 0.10) (kept over a floor, or within `SEARCH_NEAR_BEST` of the best once one is) and the best exchange of each conversation is returned as passages labelled `you` / `agent` / `summary` with the date and the conversation. Exchange rows are never facts: fact recall and the turn's block never return them.

```python
from motet.core.memory.conversation_search import parse_date_range

found = manager.search_conversations("what did we decide about the boat last week?", motet_context=motet)
found["results"][0]["passages"]   # [{"speaker": "you", "text": ...}, {"speaker": "agent", "text": ...}]
parse_date_range("what did we say in August?")   # {"start": ..., "end": ..., "phrase": "in august"}
```

#### Public shapes (`public.py`)
The one mapping from the manager's rows and results to what `motet.memory` returns: the SDK's `Fact`, `FactRef`, `StoreResult` and `ForgetResult` (`motet_sdk.models`), and to what `motet.conversations.search` returns, `ConversationSearchResult` (`public_conversation_search`: no row ids, raw similarity, `via`, counts or timing). The runtime helper uses it on both of its paths (the `core.memory_*` command and the manager), so bundles, the agent's memory tools and the bundle process upcalls never see tenant, project or principal ids, scope, tags, metadata, evidence or the writer. `relevance` is the recall's fused score (or a forget candidate's match score) clamped to 0..1; `owner` is `organization` for a project fact.

```python
from motet.core.memory.public import public_facts, public_store_result

facts = public_facts(manager.hybrid_retrieve(query="where do I live?", motet_context=motet), ranked=True)
facts[0].text, facts[0].owner, facts[0].relevance
stored = public_store_result(manager.store_memory(content="You live in Lisbon", type="fact", long_term=True,
                                                  scope=MemoryScopeType.PRINCIPAL, motet_context=motet))
stored.status   # "current", or "held" for a fact stored with conflicts_with
```

#### Fusion (`fusion.py`)
The signals long-term recall fuses with cosine similarity, over the decrypted candidate facts only: keyword coverage (text, subject, entities) and the question's names and numbers. `admit` decides recall (cosine >= 0.30, keywords >= 0.5, or an entity); `fused` ranks.

#### Scoping (`scoping.py`)
Scope strategies: a row's scope type (`working`, `conversation`, `principal`, `global`) and scope id from the verified identity.

#### Infrastructure
- **`base.py`**: abstract base classes for the KV and vector stores
- **`__init__.py`**: store registry and backend selection

### Notes
- Use `store_registry.register/build/get/list/supports` for a consistent API across backends.
- Registries conform to `BaseRegistry[T]` (see `motet.core.types`).
- Every memory vector is a tenant's; a vector write, query, delete or clear without a usable tenant raises `ValueError`. Indexes are created by the platform; the stored-data migrations rebuild an index whose schema drifted.
- Every FT.SEARCH (`query`, `clear_all`) logs and raises on failure. A missing tenant index raises `SearchIndexNotProvisioned` (`motet.core.distributed.search_errors`). `hybrid_retrieve` raises when its vector half fails. The turn's memory recall stage logs `memory_recall_context_failed`, records `memory_error` / `memory_error_type`, and continues without recalled memory.
- Episodes (`assistant_response`, `conversation_transcript`, `tool_invocation`, `user_message`) belong to their conversation: storing one with `long_term=True` raises, and long-term recall never returns them.
- `store_memory` files a row under `metadata["conversation_id"]` when set, falling back to the caller's context id, so a command can write rows onto another conversation (e.g. `core.spawn_agents` persisting a child's first turn).

### Planned
- A reranker, and a stronger embedding model (the embedding evaluation measures both).
- Scheduled maintenance: retention deletes, merges, re-embedding; export.

### When rows get vector-indexed

| Config | Default | Effect |
|--------|---------|--------|
| `MOTET_ENABLE_VECTOR_MEMORY` | `false` | Master switch: must be `true` for any vector indexing (Valkey Search) |

**Flow:** A row is written to KV first. A fact, a summary or a transcript record (long-term) dispatches `core.memory_vector_index` fire-and-forget; a dispatch that fails raises. Indexing is async; `core.memory_vector_index` embeds with the worker's `EmbeddingService` (`add_with_vectors`), else the store's own embedder. Episodes and working rows are never indexed.

### Configuration (env)
- `MOTET_MEMORY_SHORT_TERM_TAG` (default `stm`)
- `MOTET_ENABLE_VECTOR_MEMORY`, plus Valkey-specific settings
- Valkey index (optional overrides): `MOTET_MEMORY_VECTOR_VALKEY_INDEX`, `MOTET_MEMORY_VECTOR_VALKEY_PREFIX` (defaults in `valkey_vector_store.py`)
- Agent-aware memory segmentation: `MOTET_MEMORY_AGENT_SCOPE_MODE=disabled|prefer|strict` (default `prefer`): in `strict` and `prefer` the KNN filters on the `agent_id` TAG (the principal's side only; project facts belong to no agent). Chat stamps `memory_agent_scope_mode` into turn metadata, which the manager prefers over the worker's Config
- Agent facet tag prefix: `MOTET_MEMORY_AGENT_TAG_PREFIX` (default `agent:`)
- `MOTET_MEMORY_TOOLS_STARTING`: `core.memory_store` and `core.memory_recall` in every agentic turn's starting tools (off by default)

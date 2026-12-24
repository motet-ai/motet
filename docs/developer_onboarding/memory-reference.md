# Memory reference

The reference for [memory](./memory-management.md): a fact's record, how recall scores, summaries, the organization's policy, how facts are kept apart, the agent's tools, the commands, the CLI and the API.

## A fact's record

| Field | Meaning |
|-------|---------|
| `kind` | `preference`, `profile`, `instruction`, `plan`, `event` or `knowledge` (the default) |
| `subject` | What it is about, as a short phrase (`"home city"`). A newer fact of the same person with the same subject supersedes it |
| `source` | `user_stated` (the person said it or asked to remember it), `user_confirmed`, `tool_result`, or `inferred` (code or the agent concluded it; the default). `admin` marks a project fact a tenant admin wrote, `bundle` one a bundle wrote (its name in `bundle`) |
| `entities` | Names it mentions, lower case |
| `confidence` | 0 to 1; 1.0 for stated or confirmed, 0.6 for inferred when omitted |
| `pinned` | Injected into every turn, whatever the message: when the person or an admin pins it, when it is safety-critical, or automatically for a profile fact the person stated or confirmed (or an admin wrote) |
| `pinned_explicitly` | The pin was asked for, not automatic; explicit pins come before automatic ones |
| `safety_critical` | An allergy or intolerance, or a dietary restriction kept for a health or religious reason. Pinned when written, and injected before every other pinned fact |
| `evidence_span` | The person's words it was taken from |
| `valid_from`, `valid_to`, `superseded_by`, `supersedes` | When it was true and what replaced it |

## Recall

Recall by query is long-term recall of facts in this project, the person's and the project's, from any of their conversations. It combines three signals: keyword coverage of the query against the facts (kept at coverage 0.5 or more), vector similarity against embeddings (kept at cosine similarity 0.30 or more), and a recency weighting that favours newer facts. Without a query it returns the newest facts. Only facts are returned, current ones unless `include_superseded=True`, and recall is never narrowed to one conversation: a fact stored in one chat is recalled in the next.

A failed vector search is an error, not an empty result: `core.memory_recall` raises instead of returning fewer facts, and an empty list means no fact matched.

## Summaries

Once a conversation has been quiet for 30 minutes, `core.memory_summarize` writes a short summary of it, written to the person and never a fact. A summary is the conversation's gist beyond any one exchange, so a conversation needs at least two exchanges that are not greetings or thanks to get one, and a summary is refreshed only after about 3,000 characters of new conversation, from the summary and the newer turns. `GET /api/v1/conversations/{id}` and `motet.conversations.get` return it as `summary` (`text`, `sentences` with the fact ids each states, `summarized_at`, the newest turn it covers), or null before the conversation has gone quiet or when it is too short for one. Forgetting a fact also removes the summary sentences that state it; turning "don't remember this chat" on deletes the summary.

## The memory policy

An organization's admins set the **memory policy** with `PUT /api/v1/memories/policy`: memory and extraction on or off for the whole organization (off there is final), and per project and per agent (`memory`, `extraction`, the fact `kinds` kept, `retention_days`, after which facts are no longer used and are deleted within 6 hours, standing instructions kept, and `search_retention_days`, how long transcript records are kept for conversation search: 365 days unless set, 0 for the life of the conversation); the extraction model and a monthly extraction budget; sensitive categories to keep; summaries and how many quiet minutes start one; and how bundles' project facts are taken (`bundle_project_facts`: `off`, `review` or `direct`, at the organization, per project and per bundle under `bundles`). `GET /api/v1/memories/policy?agent_id=...` shows what it resolves to for a project and agent.

## Scopes and isolation

### Tenant, project and person

Memory takes no tenant, project or person argument. All three come from the verified principal on the context, so there is no parameter through which a command could reach another tenant's or another person's facts:

```python
# A fact of motet.principal_id, in motet.project_id of motet.tenant_id
motet.memory.store("You prefer concise answers", kind="preference", subject="answer style")
```

**How it works**:

- **Identity from the context**: the memory manager raises `ValueError` when `tenant_id`, `project_id` or `principal_id` is empty, rather than falling back to a default
- **Keys**: rows live under `{tenant_id}:mem:{project_id}:{memory_id}`
- **Vector index**: `tenant_id`, `principal_id`, `agent_id` and `conversation_id` are TAG fields, so filtering happens server-side in Valkey Search rather than as a post-filter
- **Forget**: an id or a match that names another person's fact is skipped

If isolation were a keyword argument, a command that forwarded user-controlled input into `store()` would be a cross-tenant write. Because the values come from the verified principal instead, there is no argument to get wrong.

### Agent segmentation

When several agents run in the same project, each fact records the agent that wrote it (`metadata["agent_id"]`, an `agent:<agent_id>` tag, and the `agent_id` TAG field in the vector index). `MOTET_MEMORY_AGENT_SCOPE_MODE` sets how much of a person's facts one agent recalls:

| Mode | Behavior | Use Case |
|------|----------|----------|
| `disabled` | Every agent recalls all of the person's facts | Single-agent deployments |
| `prefer` (default) | The agent's own facts when it has any, otherwise all of the person's facts | Multi-agent with shared knowledge |
| `strict` | Only the facts this agent wrote | Hard separation between agents |

Project facts belong to no agent and are kept in every mode. Agent scope is a soft policy **inside** one person's memory; it never reaches another person's facts. Chat stamps the API Config value of `memory_agent_scope_mode` into turn context, and workers honor it, so the gateway setting applies even when a worker's boot env differs.

```bash
export MOTET_MEMORY_AGENT_SCOPE_MODE=prefer  # disabled|prefer|strict
export MOTET_MEMORY_AGENT_TAG_PREFIX=agent:  # prefix of the agent tag
```

### Enforcement

```bash
# Tag every memory with tenant:{id} and filter reads by that tag.
# Also makes tenant_id mandatory on memory commands rather than merely expected.
export MOTET_TENANT_ENFORCE_MEMORY_FILTER=true
```

This flag is defense in depth, not the isolation boundary itself. Tenant scoping already comes from the verified principal and the `{tenant_id}:mem:…` key prefix; the flag adds a tag-level filter on top. See [Isolation and encryption](./isolation-and-encryption.md).

## Agent memory tools

The default agent catalog exposes three memory tools:

| Tool | Parameters | Job |
|------|------------|-----|
| `core.memory_store` | `content`, `source` (`user_stated` or `inferred`; required), `kind`, `subject`, `entities` | Remember a fact about the person at once, written to them in one sentence. The model reuses `subject` when a fact changes, so the new one supersedes the old. The result names what it replaced |
| `core.memory_recall` | `query`, `limit`, `include_superseded` | Look up the person's and the project's facts by meaning, with source and date (a superseded fact marked replaced, a held one marked held). Chat already injects relevant current facts each turn; the model calls this when that is not enough or the question is about the past |
| `core.memory_forget` | `description`, `subject`, `memory_ids` | Forget what the person asked to forget. For "forget that ..." the model passes `description`, copying the fact's text when it is in the injected facts ("You moved to Lisbon last month"), and for "forget where I live" also `subject` ("home city"). The facts injected into a turn carry no ids, so this is one call; when nothing matches, the result lists the closest facts with ids for a second call by `memory_ids` |
| `core.conversation_search` | `query`, `limit`, `include_current`, `include_older`, `conversation_id` | Find what was said in the person's own past conversations in the project ("what did we decide about the boat?", "what did you tell me about visas last week?"): passages of what the person and the agent said, with the date and the conversation. Date words in the query put what was said then first, one result per conversation. The asking conversation is left out unless `include_current`. `include_older` also searches the person's conversations with no turn for 30 days, exchange by exchange, which happens on its own when nothing else matched |

Store and recall are pinned on memory intent ("remember", "what do you know about me", "your memory", "have I told you"). Forget is pinned only on forget-intent phrases (`forget that`, `please forget`, `forget my`, `forget about`, `stop remembering`); "don't forget" still pins store and recall. Conversation search is pinned on questions about what was said ("what did we decide", "you told me", "last time we", "in another chat"). A request to keep something in mind said in other words or another language ("Always keep in mind that …", "From now on …", "Garde en tête que …") gets no store tool; background extraction recognizes it by meaning and stores the fact pinned, so it is in every later chat. Setting `MOTET_MEMORY_TOOLS_STARTING=true` puts store and recall in every turn's tools; it is off until the memory evaluation shows that costs no extra steps. `core.note` is a comment on the turn and does **not** write memory.

## Memory commands

| Command | Data Class | Description |
|---------|-----------|-------------|
| `core.memory_store` | `MemoryStoreData` | Store one row. A `long_term` or `principal` row is a fact (`source`, `kind`, `subject`, `entities`, `confidence`, `pinned`, `safety_critical`, `evidence_span`); the runtime also writes transcript rows and turn scratch through it (`type`, `metadata`, `scope_type`, `working`, `conversation_id`) |
| `core.memory_recall` | `MemoryRecallData` | The person's and the project's facts (`query`, `limit`, `include_superseded`); returns `items` and `count` |
| `core.memory_forget` | `MemoryForgetData` | Forget the person's facts by `memory_ids`, `description` or `subject`, with the facts they superseded |
| `core.memory_vector_index` | `MemoryVectorIndexData` | Async: embed one stored row and upsert it into Valkey Search |
| `core.memory_extract` | `MemoryExtractData` | Background: extract one turn's facts and reconcile them with the person's stored facts (dispatched after each turn) |
| `core.memory_summarize` | `MemorySummarizeData` | Background: write or refresh a quiet conversation's summary |
| `core.memory_index_exchange` | `MemoryIndexExchangeData` | Background: write the turn's transcript record for conversation search (dispatched after each turn) |
| `core.conversation_search` | `ConversationSearchData` | Passages from the caller's own conversations (`query`, `limit`, `include_current`, `include_older`, `conversation_id`) |

A bundle uses [`motet.memory`](./sdk-memory-and-search.md#memory), which runs the first three for it.

## Vector indexing lifecycle

When a fact is stored, it goes through a two-phase process:

```mermaid
sequenceDiagram
    participant Caller
    participant MemoryManager
    participant KV as KV Store (Redis)
    participant Worker as Worker (async)
    participant Valkey as Valkey Search Index

    Caller->>MemoryManager: store_memory(text, fact fields)
    MemoryManager->>KV: Write sealed MemoryItem
    KV-->>MemoryManager: memory_id
    MemoryManager-->>Caller: memory_id (immediate)
    MemoryManager--)Worker: dispatch core.memory_vector_index
    Worker->>KV: Load MemoryItem by id
    Worker->>Worker: Compute embedding (EmbeddingService)
    Worker->>Valkey: HSET + add_with_vectors
    Note over Valkey: Now searchable via FT.SEARCH
```

**Key points:**

- **KV is the source of truth.** Text and record are sealed in the KV store. The vector index holds embeddings and retrieval metadata (ids, tags, identity fields, and a fact's state, kind and source), never fact text.
- **Indexing is async from a command.** `store` returns after the KV write, and `core.memory_vector_index` embeds the fact on a worker. A fact written through the memories API is indexed before the response.
- **Search by meaning is eventually consistent.** A fact is not found by meaning until the index command completes (typically sub-second, not guaranteed under load).
- **Hydration on read.** A vector hit carries only an id and a score (`search_score` is cosine similarity); the command layer replaces it with the full row from KV, and a hit whose row is gone is dropped.
- **Episodes are never indexed.** Storing a transcript row, reply, tool invocation or user message with `long_term=True` is an error.

**Configuration:**

```bash
# Master switch for vector indexing
export MOTET_ENABLE_VECTOR_MEMORY=true

# The stack's embedding model (memory, transcript records, artifact chunks and the tool catalog)
export MOTET_EMBEDDING_MODEL=google/embeddinggemma-2
```

## The CLI

`motet memories` reads and changes facts through the memories API. A person works on their own facts in their project:

```bash
# Your facts, then the project's (filters run in the CLI over what the API returns)
motet memories list
motet memories list --kind preference --status held --contains lisbon --no-project

# Remember, edit, confirm, forget
motet memories remember --text "I'm vegetarian" --kind preference --subject diet
motet memories edit <fact_id> --text "I eat fish" --pin
motet memories confirm <fact_id>
motet memories forget <fact_id> [<fact_id> ...]
```

`memories admin` is for a tenant admin (a platform admin for any tenant); `--tenant-id` / `--project-id` pick the scope:

```bash
motet memories admin summary --tenant-id acme --project-id default
motet memories admin person <principal_id>                          # no text
motet memories admin view <principal_id> --reason "Support ticket 4411"
motet memories admin export <principal_id> --reason "The person asked for their data"
motet memories admin forget-person <principal_id> --all --reason "Account closed" --yes
motet memories admin project list
motet memories admin project remember --text "Support hours are 9 to 5 CET" --kind knowledge
motet memories admin project forget <fact_id>
motet memories admin policy show --agent-id core.default
```

Search by meaning runs on a worker:

```bash
motet memories search "what do I eat?"                                         # your facts and the project's
motet memories search --conversations "what did we decide about the boat last week?"   # what was said, with dates
```

## Memory API

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/v1/memories/facts` | The caller's facts in their project, with source, status (`current`, `held`, `superseded`) and dates, then the project's facts (owner `organization`, read-only) |
| `POST` | `/api/v1/memories/facts` | Remember a fact the caller states |
| `PATCH` | `/api/v1/memories/facts/{fact_id}` | Edit one of the caller's facts (new text supersedes it; `confirm` makes an inferred fact `user_confirmed`) |
| `DELETE` | `/api/v1/memories/facts/{fact_id}` | Forget one of the caller's facts, with the facts it replaced |
| `GET` | `/api/v1/memories/facts/search` | The caller's facts and the project's that match a query by meaning, with a score |
| `GET` | `/api/v1/memories/conversations/search` | Passages from the caller's own conversations in the project: what the person and the agent said, with dates; date words in `q` put what was said then first. `include_older=true` also searches the caller's conversations with no turn for 30 days (also run when nothing else matched); `older` in the answer says whether it ran |
| `PUT` | `/api/v1/memories/conversations/{conversation_id}/extraction` | "Don't remember this chat": turn fact extraction and conversation-search indexing off (its search rows are deleted) or on, also for a new chat before its first message |
| `GET`, `PUT` | `/api/v1/memories/policy` | Tenant admins: the organization's memory policy and what it resolves to for a project and agent |
| `GET` | `/api/v1/memories/facts/summary` | Tenant admins: each person's facts counted by kind, source and status (no text) |
| `GET` | `/api/v1/memories/facts/people/{principal_id}` | Tenant admins: a person's facts without text |
| `POST` | `/api/v1/memories/facts/people/{principal_id}/view` | Tenant admins: read a person's facts inside an open case that covers them or with a reason, recorded in Audit |
| `POST` | `/api/v1/memories/facts/people/{principal_id}/export` | Tenant admins: export a person's facts for their own request (recorded in Audit) |
| `POST` | `/api/v1/memories/facts/people/{principal_id}/forget` | Tenant admins: forget some or all of a person's facts (recorded in Audit) |
| `GET`, `POST` | `/api/v1/memories/facts/project` | Tenant admins: the project's facts (an admin's, taken as true; a bundle's, with `bundle_id` and, while it waits, `review`; `bundle_id` filters) |
| `DELETE` | `/api/v1/memories/facts/project/{fact_id}` | Tenant admins: forget a project fact |
| `POST` | `/api/v1/memories/facts/project/{fact_id}/approve` | Tenant admins: a bundle's project fact waiting for review becomes current (recorded in Audit) |
| `POST` | `/api/v1/memories/facts/project/{fact_id}/reject` | Tenant admins: a bundle's project fact waiting for review is deleted (recorded in Audit) |
| `POST` | `/api/v1/memories/facts/project/forget-bundle` | Tenant admins: forget every project fact one bundle wrote (recorded in Audit) |

```bash
curl -X POST $MOTET_API_URL/api/v1/memories/facts \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text": "I prefer email over phone calls", "kind": "preference", "subject": "contact channel"}'
```

An admin does not read a person's fact text by default: the summary and the per-person list carry counts, kinds, sources and dates. The View, export and admin forget need an open case of the admin's that covers the person, or a `reason` of 5 to 500 characters (`403` without either). They write an Audit row first (`api.memory_view`, `api.memory_export`, `api.memory_forget`, with the case or the reason); if that row cannot be written the request answers `503` and nothing is read or deleted. When the organization's admin access to people's data is `off`, they are refused, and so is the per-person list: the summary's counts are all an admin sees.

Manage › Data › Memory is the screen over these routes for an organization's admins. **People** lists each person's facts as counts and opens one person's facts as rows without text, with View (the text for that visit only), Export (a JSON file for the person) and Forget (some or all). Each dialog says "Recorded under case …" when one of the admin's open cases covers the person, and asks for a reason otherwise; each links to the Audit record it wrote. Under `off` the person's panel shows their counts and says why there is no list. **Project facts** lists, adds and forgets the facts every agent in the project takes as true.

## Troubleshooting

### Memory Not Storing

**Problem**: `motet.memory.store` raises or stores nothing

**Solutions**:

1. A `PermissionError` names the missing manifest declaration: store and forget need `memory: read_write`
2. `duplicate_of` in the result means the text was already a current fact
3. Check memory backend: `echo $MOTET_MEMORY_BACKEND`; verify Redis: `redis-cli ping`
4. Check the memory policy: `motet memories admin policy show --agent-id <agent>` (memory off for the organization, project or agent)
5. Review logs: `motet local logs | grep memory`

### Memory Not Retrieving

**Problem**: Recall returns no facts

**Solutions**:

1. Recall returns facts only: transcript rows, summaries and a bundle's state are never in it
2. Check scope: the command must run for the person and project the facts belong to
3. Check vector memory: `echo $MOTET_ENABLE_VECTOR_MEMORY` (by meaning needs the index)
4. Check agent scope mode: with `strict`, an agent recalls only the facts it wrote
5. List what is there: `motet memories list` as the person, or `motet memories admin person <principal_id>` as a tenant admin

### Nothing Extracted

**Problem**: The person stated a fact but nothing was remembered

**Solutions**:

1. Extraction runs only for chat agents (`selectable: true`) unless the agent sets `memory_extraction: true`
2. "Don't remember this chat" may be on for the conversation
3. Look for the turn's `memory_extraction_done` log line: its `outcome` (`nothing`, `refused`, `off`, `conversation_off`, `budget`, `model_failed`, ...) says why
4. A held fact waits for the person's review in their Memory panel

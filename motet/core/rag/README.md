# Motet Core RAG

## Overview

`motet.core.rag` indexes `PreparedArtifactChunk` records into tenant-scoped Valkey Search indexes and retrieves passages for the agent's file tools: `core.search_artifacts` (search), `core.artifact_read` by section (`list_scoped_chunks`), and the Files section and `core.artifact_list` (`indexed_files`, one `FT.AGGREGATE` per person). Context preparation retrieves nothing itself.

Artifact preparation and chunking live in `motet.core.artifacts.preparation`. Built-in strategies currently cover plain text/Markdown, JSON/tool output, structure-aware DOCX, and broader office documents. Image artifacts continue to use multimodal context injection; CLIP-style image embeddings remain future work.

## Flow

```mermaid
flowchart LR
 SourceArtifact[SourceArtifact] --> PrepSelector[ArtifactPrepSelector]
 DerivedText[DerivedTextArtifact] --> PrepSelector
 PrepSelector --> PrepExecutor[ArtifactPrepExecutor]
 PrepExecutor --> PreparedChunks[PreparedArtifactChunk]
 PreparedChunks --> EmbeddingService[EmbeddingService]
 EmbeddingService --> ValkeyIndex[ValkeySearch]
 SearchTool[core.search_artifacts] --> RetrieveCommand[rag_retrieve_context]
 RetrieveCommand --> ValkeyIndex
 RetrieveCommand --> Passages[Passages for the model]
 FilesSection[FilesContextProvider] -->|indexed_files| ValkeyIndex
```

## Configuration

Artifact RAG is on by default (`MOTET_ARTIFACT_RAG_ENABLED=false` turns it off). Its settings:

```bash
MOTET_ARTIFACT_RAG_ENABLED=true
MOTET_ARTIFACT_RAG_INDEX_ON_DERIVATION=true
MOTET_ARTIFACT_RAG_TOP_K=5
MOTET_ARTIFACT_RAG_SIMILARITY_THRESHOLD=0.0
MOTET_ARTIFACT_RAG_HYBRID_ENABLED=true
MOTET_ARTIFACT_RAG_VECTOR_WEIGHT=0.5
MOTET_ARTIFACT_RAG_LEXICAL_WEIGHT=0.5
MOTET_ARTIFACT_RAG_CANDIDATE_MULTIPLIER=10
MOTET_ARTIFACT_RAG_CHUNK_SIZE=2000
MOTET_ARTIFACT_RAG_CHUNK_OVERLAP=300
MOTET_ARTIFACT_RAG_TOKEN_BUDGET=4000
MOTET_ARTIFACT_RAG_INLINE_TOKENS=16000          # an attached document goes in whole up to this, else its outline
MOTET_ARTIFACT_RAG_CONVERSATION_TOKENS=48000    # shared by every attachment in the conversation, newest first
```

Set these on the platform (the stack `.env`): a Firecracker worker or bundle seat gets every `artifact_rag_*` setting the platform's lifecycle backend runs with on each wake (`motet/core/seat_config.py`), and a Docker seat inherits its template worker's environment.

Workers use the centralized `EmbeddingService` from worker context. In Docker Compose this should point at the `embedding-server` sibling rather than loading SentenceTransformer inside the worker.

## Artifact Eligibility

Durable artifact eligibility is stored on the source artifact metadata. `artifact_indexing_enabled=false` prevents `core.prepare_artifact_index` from writing chunks for that source and removes existing chunks when the Manage UI disables indexing through the Artifacts API. Per-strategy overrides are stored in `disable_strategies`.

## Scope Enforcement

Retrieval is fail-closed. Conversation-scoped retrieval requires:

- `tenant_id`
- `project_id`
- `principal_id`
- `role`
- `conversation_id`

Chunk indexes are tenant scoped with names like `artifact_chunks:{tenant_id}` and keys like `artifact_chunk:{tenant_id}:{source_artifact_id}:{prep_strategy_id}:{chunk_index}`.

The index uses vector search plus TAG/NUMERIC metadata filters and holds no text. `coordinates`, strategy metadata and `filename` are stored in the HASH in clear for retrieval and citation formatting; the chunk's `content_text` and `structured_payload` are sealed in the HASH as `_envelope` (the encrypted payload store, context `artifact_chunk`, under the tenant's key and bound to the chunk's key and its tenant, project and principal labels). `ArtifactChunkRepository.seal_content` writes it and `open_content` opens it; every read path opens a chunk before it reaches the retriever, and a chunk that does not open raises `RecordUnreadable`. The stored-data migration `0011_sealed_chunk_text` seals rows written before this format.

## Hybrid Retrieval

Retrieval uses application-layer hybrid fusion by default. The retriever over-fetches vector candidates from Valkey Search and takes its lexical candidates from the project's sealed term index (`lexical_candidates`: keyed term handles in posting lists, BM25 before any row is opened, `motet/core/retrieval/`), scores both sets for keywords and phrases over their opened text, then merges candidates by reciprocal rank (the lexical rank discounted by the chunk's coverage of the question's terms; equal weights by default), so a model's cosine scale never buries a lexical hit. `list_scoped_chunks` lists the chunks of named artifacts (the position-ordered read); no path scans the project. `tests/evaluation/artifact_rag/` measures this path against a committed baseline. Deleting an artifact deletes its chunks (`drop_artifact_chunks`, called by both artifact stores). `sources.py` maps an artifact to the source and derived text that get indexed (the reindex API and the platform share it); `reindex_queue.py` reindexes, a few at a time as each artifact's owner, the indexed artifacts a rebuild restored after Valkey lost their chunks. All Valkey I/O (`FT.SEARCH`, `SCAN`, `HGETALL`, index create/drop, chunk `HSET`/`EXPIREAT`, deletes) goes through the shared `motet.core.distributed.valkey_search` client, which also builds the HNSW field and the KNN search (with `LIMIT 0 k`, so the over-fetch is not cut to 10 rows).

## Search Results

The retriever orders this conversation's close matches first (within `CONVERSATION_CLOSE_FRACTION`, 0.9, of the best fused score) and says identical text once (by `content_hash`), so copies of one file give one passage. `core.search_artifacts` returns each passage as file, page, section, `artifact_id` and text.

## Disabled and Missing Scope

With `artifact_rag_enabled` false nothing is indexed, the Files section is left out and the search returns no passages. Conversation-scoped retrieval without a conversation id fails closed.

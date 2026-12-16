## Package: artifacts

**Artifact storage and metadata** for uploads, derived text, and RAG-facing source material behind a typed protocol (**`ArtifactStoreProtocol`**) with Redis and S3-compatible implementations plus tenant-scoped wrappers.

### Purpose

- **Durable blobs + metadata**: `ArtifactKind`, `ArtifactMetadata`, and store implementations isolate persistence from orchestration commands.
- **Scoped access**: `ScopedArtifactStore` applies tenant/context rules so callers do not bypass isolation at the edges.
- **Preparation pipeline** (`preparation/`): Pluggable strategies select extractors/normalizers before chunk embeddings and Valkey indexing (see and `motet.core.rag`).

### Flow (high level)

```mermaid
flowchart LR
 Upload[Writes / derivation] --> Store[Redis / S3 store]
 Store --> Prep[preparation strategies]
 Prep --> Chunks[PreparedArtifactChunk]
 Chunks --> RAG[motet.core.rag]
```

### Core components

#### Types and protocol

- **`types.py`**: `ArtifactKind`, `ArtifactMetadata` and related enums/structs consumed by APIs and commands.
- **`protocol.py`**: Abstract store contract implementations must satisfy.
- **`indexes.py`**: the listing sets both stores keep (tenant, kind, source, conversation, project and person in a project), which set a listing reads, and the page read that drops ids of artifacts that are gone. The sets never expire.
- **`sources.py`**: where a person's artifact came from (`artifact_source`: upload, tool result, screenshot, generated image) and whether their Files panel lists it under "From your chats" (`from_chats`).
- **`deletion.py`**: `delete_principal_artifacts` (everything one person stored in a project) and `delete_conversation_artifacts` (what one conversation made: tool results, tool arguments, generated images and what was derived from them; uploads stay).

#### Backends

- **`redis_artifact_store.py`** / **`get_artifact_store`**: Redis-backed payloads (default when `MOTET_ARTIFACT_STORE_BACKEND=redis`).
- **`s3_artifact_store.py`**: S3-compatible payload store (Redis still holds metadata/indexes). Local distributed compose uses **SeaweedFS** (`weed mini`) via `MOTET_ARTIFACT_STORE_BACKEND=s3`; EC2 uses AWS S3. Object I/O uses **obstore**. **`s3_transport.py`** is the put/get/range/delete/list adapter. The S3 sidecars are the artifacts' record: `rebuild_artifact_indexes(tenant_id)` writes a tenant's metadata and listing indexes back from them when Valkey lost them (the platform's ingest calls it), and a delete also drops the chunks indexed from the artifact. Inspect with `motet artifacts` (or SeaweedFS Admin UI on `:23646` locally).
- **`scoped_store.py`**: Namespaced wrapper enforcing scope on top of another store.

#### Delivery helpers

- **`range_utils.py`**: HTTP `Range` header parsing and payload slicing for `206 Partial Content` delivery.
- **`playback_tokens.py`**: Short-lived HMAC tokens that let browser media elements stream artifacts via `GET /api/v1/artifacts/{id}/stream?token=...` without auth headers.

#### Preparation (`preparation/`)

- **`selector.py`**, **`executor.py`**, **`strategies/`**: Pick a strategy per artifact, run preparation, emit normalized content for hashing/chunking. Strategy modules include text, office and DOCX paths; the office and DOCX strategies parse on a thread (`run_blocking_io`) so a large document does not hold the worker loop.

### Notes

- **`seat_credentials.py`**: how a Firecracker seat reaches its tenant's objects without a bucket key. The API side (`issue_seat_credentials`, behind `POST /api/v1/artifacts/seat-credentials`) assumes the stack's seat artifact role (`MOTET_SEAT_ARTIFACT_ROLE_ARN`) with a session policy narrowed to `{prefix}/tenant/{T}/` for the lease's tenant. The seat side (`SeatLeaseCredentialProvider`) is the obstore credential provider the S3 transport uses when `artifact_store_s3_credential_source=seat_lease` (set by the seat's wake): it asks with the seat's vault lease and refetches five minutes before expiry. Without the role, seats use the store settings in their own environment.
- **Unreadable payloads**: an artifact (or bundle package) that is stored but does not decrypt raises `RecordUnreadable` from both stores; `None` means absent or out of the caller's scope. The API answers it as 500 `record_unreadable`.
- **Unreadable metadata**: the S3 store's `get_metadata` raises `RecordUnreadable` when the stored `metadata` is not a JSON object (never `{}` in its place); `list` leaves that one artifact out of its page with a warning and keeps its index entry.
- **Metadata updates**: `update_metadata` never writes over metadata it could not read. Stored metadata that does not parse raises `RecordUnreadable` (S3 store). The Redis store's rewrite is a bare `HSET`, which keeps the key's TTL without reading it, and a record past its `expires_at` is not written back.
- **Portal I/O**: the Redis artifact store wraps whole `put` / `get` / `get_range` / `get_metadata` / `update_metadata` / `list` / `delete` methods in `run_blocking_io`. The S3 store keeps Redis indexes on the portal facade, awaits obstore `*_async` via `run_async_safe`, and uses `run_blocking_io` only for envelope encrypt/decrypt. The API download/stream path is off-portal and stays inline.
- **Retention**: artifacts are durable by default. Callers may pass `ttl_seconds`
 for explicitly transient artifacts; the store does not apply a global default
 expiration. The files a chat makes (screenshots, generated images, files
 tools wrote) are the person's: they stay until the person deletes them, one
 at a time, all at once (`delete_chat_files`) or with the conversation when
 asked. Clearing a conversation always deletes what it stored for its turns
 (tool arguments, tool results kept as JSON; `delete_conversation_artifacts`,
 through the conversation's listing set).
- **Shared files**: a project's shared files (uploads and files from chats;
 `project_files.shareable`) are listed from its shared set
 (`{T}:idx:art:tenant:{T}:project:{P}:shared`, `list_shared`), which
 `set_project_share` keeps in step with each file's mark.
- **Indexing policy**: eligibility and per-strategy flags live on artifact metadata (see **`motet.core.rag`** README for retrieval scope and env toggles tied to indexing).
- **Commands**: derivation commands live in `motet/core/commands/builtin/derivation.py`; preparation and index commands in `motet/core/commands/builtin/rag.py`.

### Related

- RAG ingest and retrieval: **`motet/core/rag/`**

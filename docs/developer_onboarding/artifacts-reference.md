# Artifacts reference

Every artifact kind, the routes under `/api/v1/artifacts`, the artifact store in code, and the modules behind them. What an artifact is and how a file reaches the model is in [Artifacts and Multimodal Context](./artifacts-and-multimodal-context.md).

## Artifact kinds

Artifacts are classified by **kind** (see `ArtifactKind` in `motet.core.artifacts.types`):

| Kind | Description |
|------|-------------|
| `user_upload` | Raw user-uploaded file (PDF, image, etc.) |
| `tool_artifact` | Raw tool output stored for transcript reconstruction |
| `tool_arguments` | A tool call's full arguments, when they are too large to keep inline |
| `generated_image` | An image a model produced |
| `derived_text` | Extracted text from a document (e.g. PDF/DOCX) |
| `derived_ocr` | OCR text from images or scanned PDFs |
| `derived_page_image` | Rendered page image (e.g. for vision models) |
| `derived_embedded_image` | An image found inside a document |
| `derived_image_*` | Image variants (thumb, base, detail, ROI) for provider/model needs |
| `derived_video_*` | A video's poster and keyframes (JPEG) and its transcript (text) |
| `bundle_package` | The bytes of one published bundle version |
| `unknown` | Fallback when kind is not set |

**User uploads** can have **derived artifacts** (e.g. `extracted_text`, `page_images`) produced by the derivation pipeline and linked via `source_artifact_id` / metadata.

Artifact metadata is a scoped JSON bag for client-owned enrichment such as filenames, conversation links, source-system identifiers, and `artifact_tags`. Tags are normalized non-empty strings. The REST metadata patch endpoint appends new `artifact_tags` by default so post-upload enrichment can add labels without losing existing tags.

## Artifacts API

REST API for listing, uploading, and downloading artifacts (see `interfaces/api/v1/artifacts.py`).

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/artifacts` | List artifacts (optional filters: `kind`, `conversation_id`, `q` contains match; pagination: `limit`, `offset`) |
| GET | `/api/v1/artifacts/search` | Semantic search over indexed chunks (`q`, optional `conversation_id`, `artifact_tags`, `scope`, `top_k`); groups hits by source artifact |
| POST | `/api/v1/artifacts` | Upload a file; body: multipart form; returns `artifact_id`, `filename`, `content_type`, `bytes`, `kind` |
| GET | `/api/v1/artifacts/indexing-status` | Bulk derived-text chunk indexing status: repeat query param `artifact_id` (max 80); includes chunk counts, derivation state, index health, and per-artifact eligibility |
| GET | `/api/v1/artifacts/{id}/metadata` | Get artifact metadata |
| PATCH | `/api/v1/artifacts/{id}/metadata` | Merge custom metadata and normalized `artifact_tags`; tags append by default unless `merge_artifact_tags=false` |
| GET | `/api/v1/artifacts/{id}/download` | Download artifact bytes (access control by tenant/principal) |
| GET | `/api/v1/artifacts/{id}/preview` | Preview (e.g. image) when supported |
| POST | `/api/v1/artifacts/{id}/reindex` | Queue preparation/indexing for the resolved source; optional `strategy_id`; pass `wait=true` for synchronous debug/test execution |
| GET | `/api/v1/artifacts/reindex-tasks/{task_id}` | Read queued/running/completed reindex task status |
| PATCH | `/api/v1/artifacts/{id}/indexing-policy` | Enable or disable durable indexing eligibility and optional disabled strategies for an artifact source |
| GET | `/api/v1/artifacts/preparation/strategies` | List registered preparation strategies |
| POST | `/api/v1/artifacts/preparation/plan` | Dry-run preparation strategy selection for a prospective artifact |
| DELETE | `/api/v1/artifacts/{id}` | Delete artifact |
| GET | `/api/v1/artifacts/files` | The caller's uploads in their project and the files shared with the project, newest first, and the files the caller's own chats produced (`from_chats`: generated images, screenshots, files tools wrote). Each file has `owned`, `shared` (`shared_by`, `shared_at`), `searchable`, `can_share`, `can_unshare`; the answer also has the project's `file_sharing` and the names of owners and sharers |
| DELETE | `/api/v1/artifacts/files` | Delete every file of the caller's in their project that their Files panel lists: uploads and the files their chats made, with what was derived from them |
| DELETE | `/api/v1/artifacts/from-chats` | Delete every file the caller's chats made in their project (screenshots, generated images, files tools wrote), with what was derived from them. Uploads and the chats themselves stay |
| DELETE | `/api/v1/artifacts` | Delete all of the caller's own artifacts in their project |
| POST | `/api/v1/artifacts/{id}/share` | `{"shared": true}` shares the caller's own file with the project (when `file_sharing` is `members`, or `admins` and the caller is a tenant admin); everyone in the project can then search, read and list it. `false` stops sharing (the owner or a tenant admin). 403 when not allowed; recorded in the audit log |
| GET | `/api/v1/artifacts/people-files` | For an admin: every person's files in the project, with name, owner, source, kind, size, date and shared state |
| POST | `/api/v1/artifacts/{id}/open` | Open a file through the access check: the caller's own, one shared with the project, or another person's inside an open case that covers them or with a reason |
| POST | `/api/v1/artifacts/{id}/admin-delete` | Delete a file: the caller's own, or another person's inside a case that covers them or with a reason |
| POST | `/api/v1/artifacts/{id}/playback-token` | Mint a short-lived playback token for streaming this artifact |
| GET | `/api/v1/artifacts/{id}/stream` | Stream an artifact inline using a playback token |
| POST | `/api/v1/artifacts/seat-credentials` | Issue a seat temporary S3 credentials that reach only its tenant's artifact objects |

All endpoints require authentication (`get_current_principal`). Artifacts are scoped by tenant/principal/project; the list and delete routes act on the caller's own artifacts.

Manage's **Data › Files** page is the organization's admins' view of the uploads in a project (`GET /api/v1/artifacts/people-files`, with `q` for part of a name and `owner_id`): each file's name, owner, kind, size, upload date and whether it is shared with the project, never its tags, conversation or text. **Open** (`POST /api/v1/artifacts/{id}/open`) shows a file's metadata and content from a link good for a few minutes; **Delete** another person's file is `POST /api/v1/artifacts/{id}/admin-delete`. The admin's own files and files shared with the project open at once; another person's private file needs an open case of the admin's that covers its owner (Manage's **Privacy › Cases** page), or a reason of 5 to 500 characters for that one action, and is recorded in the Audit page's **Access to people's data** first. When the organization's admin access to people's data is off (Manage, **Privacy**), the page shows each person's totals only.

Example metadata patch request:

```json
{
  "metadata": {"source": "memo", "memo_asset_id": "draft_123"},
  "artifact_tags": ["jersey", "signed"],
  "merge_artifact_tags": true
}
```

Preparation strategies are selected by artifact type. DOCX uploads use a structure-aware strategy that preserves heading paths and table chunks; the generic office-document strategy remains available for PDF, PPTX, ODT, RTF, and explicit fallback runs.

## Using the artifact store in code

In a bundle command, `motet.artifact_store` is bound to the command's tenant, project and user, so no identity is passed:

```python
# Store an artifact (e.g. after tool execution or upload)
artifact_id = motet.artifact_store.put(
    raw_bytes_or_dict,
    content_type="application/octet-stream",
    kind="user_upload",
    metadata={"conversation_id": motet.conversation_id},
)

# Read it back; None when it does not exist or is not this identity's
payload = motet.artifact_store.get(artifact_id)
meta = motet.artifact_store.get_metadata(artifact_id)
```

The [SDK reference](./sdk-reference.md#artifacts) lists every method. To have an artifact indexed for search, create it with `motet.commands.run("core.create_artifact", {...})`.

Runtime code gets the store itself and passes the identity on each call:

```python
from motet.core.artifacts import get_artifact_store, ArtifactKind

store = get_artifact_store()

# Store an artifact (e.g. after tool execution or upload)
artifact_id = store.put(
    payload=raw_bytes_or_dict,
    content_type="application/octet-stream",
    kind=ArtifactKind.USER_UPLOAD,
    tenant_id=tenant_id,
    principal_id=principal_id,
)

# Retrieve when building context (gated by context)
payload = store.get(artifact_id, tenant_id=tenant_id, principal_id=principal_id)
```

Orchestration and derivation use the same store; see `motet.core.commands.builtin.artifacts` and `motet.core.media.derivation_service` for upload handling and derived-artifact creation.

## Key files and modules

- **Types and protocol**: `motet.core.artifacts.types` (ArtifactKind, ArtifactMetadata), `motet.core.artifacts.protocol` (ArtifactStoreProtocol)
- **Store implementation**: `motet.core.artifacts.redis_artifact_store`, `motet.core.artifacts.s3_artifact_store`, `motet.core.artifacts.scoped_store`. Redis artifact store operations (`put` / `get` / `get_range` / `get_metadata` / `update_metadata` / `list` / `delete`) use `run_blocking_io` on a command portal. The S3 store uses `run_blocking_io` only for envelope encrypt/decrypt; Redis indexes use the portal facade and obstore uses `*_async` via `run_async_safe`.
- **API**: `motet.interfaces.api.v1.artifacts`
- **Orchestration/commands**: `motet.core.commands.builtin.artifacts`, `motet.core.commands.builtin.derivation`
- **Media/derivation**: `motet.core.media.derivation_service`, `motet.core.media.text_extraction`
- **Tool transcripts**: `motet.core.tools.transcript_service`, `motet.core.tools.rendering.*`

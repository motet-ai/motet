"""
Motet - Artifacts API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    API endpoints for managing artifacts (uploads, downloads, listing).
    Implements (Tool Artifacts) and (User Uploads).
    preparation-aware chunk indexing status (GET /indexing-status)
    and reindex (POST /{id}/reindex).
    Contains list filter (GET /?q=) and semantic chunk search
    (GET /search) for the Manage Artifacts page.
    HTTP Range delivery, playback tokens (POST /{id}/playback-token),
    and token-authenticated inline streaming (GET /{id}/stream).
    Seat artifact credentials (POST /seat-credentials): a Firecracker seat
    presents its vault lease and gets temporary S3 credentials scoped to its
    tenant's objects.
    Project files: the caller's files, the files their chats made and the
    project's shared files (GET /files), sharing an upload or a file from a
    chat with the project or no longer (POST /{id}/share), under the
    project's ``file_sharing`` setting, and deleting every file the
    caller's chats made (DELETE /from-chats) or every file of theirs the
    Files panel lists (DELETE /files).
    Opening an artifact (metadata, download, preview, playback token) goes
    through the access check: the caller's own, one shared with the
    project they act in, or another person's through a case or a reason.
    Every open but the owner's writes an access row first
    (``api.file_view``; ``api.file_download`` for a download).
    For admins: every upload in the project by name and owner
    (GET /people-files; per-person totals when the organization's admin
    data access is off), and opening (POST /{id}/open: metadata and a
    few-minute content link) or deleting (POST /{id}/admin-delete,
    ``api.file_delete``) another person's file inside a case or with a
    reason. The list, delete and delete-all act on the caller's own
    artifacts.

Dependencies:
    - fastapi: Web framework
    - motet.core.artifacts: Artifact store and types
    - motet.interfaces.api.shared.auth: Authentication
    - motet.core.rag: Valkey chunk counts for status and retrieve command
    - motet.core.artifacts.project_files: who may share, the share itself, a file as the check's item
    - motet.interfaces.api.shared.content_access: the access check and its row

Usage:
    GET /api/v1/artifacts?kind=...&source_artifact_id=...&q=...
    GET /api/v1/artifacts/search?q=...
    GET /api/v1/artifacts/files
    GET /api/v1/artifacts/people-files?q=...          (admins)
    POST /api/v1/artifacts/{id}/open   {"reason": ...} (admins; a case or a reason)
    POST /api/v1/artifacts/{id}/admin-delete           (admins; a case or a reason)
    POST /api/v1/artifacts/{id}/share   {"shared": true}
    DELETE /api/v1/artifacts/from-chats
    DELETE /api/v1/artifacts/files
    POST /api/v1/artifacts
    GET /api/v1/artifacts/indexing-status
    GET /api/v1/artifacts/{id}/metadata
    GET /api/v1/artifacts/{id}/download
    GET /api/v1/artifacts/{id}/preview
    POST /api/v1/artifacts/{id}/playback-token
    GET /api/v1/artifacts/{id}/stream?token=...
    POST /api/v1/artifacts/{id}/reindex
    POST /api/v1/artifacts/seat-credentials   (a seat's vault lease)
    DELETE /api/v1/artifacts
    DELETE /api/v1/artifacts/{id}

    An upload whose create command cannot run answers 503 (504 on a timeout)
    with ``code`` and a retry hint, like the other dispatching endpoints.
"""

from typing import Any, Dict, List, Literal, NamedTuple, Optional, cast
import asyncio
import dataclasses
import uuid
import structlog
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, UploadFile, File, Form, Response as FastAPIResponse
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ....core.artifacts import (
    get_artifact_store,
    ArtifactKind,
    ArtifactMetadata,
)
from ....core.artifacts.preparation import (
    ArtifactPayloadInfo,
    ArtifactPrepContext,
    ArtifactPrepHints,
    ArtifactPrepSelector,
    ArtifactPrepState,
    DerivedSetStatus,
)
from ....core.artifacts.protocol import ArtifactStoreProtocol
from ....core.rag.sources import conversation_of, resolve_source_and_derived
from ....core.rag.sources import indexing_enabled as metadata_allows_indexing
from ..shared.auth import (
    get_current_principal, get_seat_lease_principal, is_platform_admin, is_tenant_admin, require_tenant_access,
)
from ..shared.identity import get_principal_context
from ..shared.open_requests import work_to_finish
from ..shared.models import PrincipalLabel
from ..shared.scope import ManageAppScope, admin_project_scope, get_manage_app_scope, project_in_scope
from ....core.types import Principal
from ....core.distributed.seats.registry import TASKIQ_SEAT_ROLES
from motet.log_safety import content_shape

logger = structlog.get_logger(__name__)

#: Uploads read for the person's file list: their own newest, and the project's newest (for shared ones).
_PERSON_FILES_LIMIT = 200
#: The HTTP status of each project-file share refusal (``FileShareError.code``).
_SHARE_ERROR_STATUS = {"not_found": 404, "forbidden": 403, "setting_unknown": 503, "not_shareable": 422}

router = APIRouter(
    prefix="/api/v1/artifacts",
    tags=["artifacts"],
)

# --- Models ---

class ArtifactListResponse(BaseModel):
    """Response model for paginated artifact listing."""
    items: List[ArtifactMetadata] = Field(..., description="List of artifact metadata objects")
    total: Optional[int] = Field(default=None, description="Total number of matching artifacts (if known)")
    limit: int = Field(..., description="Maximum number of items returned")
    offset: int = Field(..., description="Number of items skipped")


class ArtifactSearchChunk(BaseModel):
    """One retrieved chunk inside a semantic artifact search hit."""

    source_artifact_id: str = Field(
        ...,
        description="Source artifact that produced this chunk",
        json_schema_extra={"example": "art_01"},
    )
    derived_artifact_id: Optional[str] = Field(
        default=None,
        description="Derived artifact that contributed the chunk text, when present",
        json_schema_extra={"example": "art_01_text"},
    )
    filename: Optional[str] = Field(
        default=None,
        description="Original filename when indexed",
        json_schema_extra={"example": "refunds.pdf"},
    )
    content_text: str = Field(
        ...,
        description="Chunk text used for retrieval and display",
        json_schema_extra={"example": "Refunds are issued within 14 days."},
    )
    similarity: float = Field(
        ...,
        description="Normalized vector similarity where higher is better",
        json_schema_extra={"example": 0.91},
    )
    hybrid_score: float = Field(
        ...,
        description="Combined vector and lexical score where higher is better",
        json_schema_extra={"example": 0.88},
    )
    lexical_score: float = Field(
        default=0.0,
        description="Keyword/phrase match score where higher is better",
        json_schema_extra={"example": 0.4},
    )
    chunk_index: Optional[int] = Field(
        default=None,
        description="Zero-based chunk index for this source",
        json_schema_extra={"example": 0},
    )


class ArtifactSearchHit(BaseModel):
    """One source artifact grouped from semantic chunk hits."""

    artifact_id: str = Field(
        ...,
        description="Source artifact ID",
        json_schema_extra={"example": "art_01"},
    )
    artifact: Optional[ArtifactMetadata] = Field(
        default=None,
        description="Hydrated source artifact metadata when the store still has the object",
    )
    filename: Optional[str] = Field(
        default=None,
        description="Best filename from chunks or artifact metadata",
        json_schema_extra={"example": "refunds.pdf"},
    )
    score: float = Field(
        ...,
        description="Best hybrid or similarity score among matched chunks",
        json_schema_extra={"example": 0.88},
    )
    snippet: str = Field(
        ...,
        description="Short excerpt from the best-scoring chunk",
        json_schema_extra={"example": "Refunds are issued within 14 days."},
    )
    chunk_count: int = Field(
        ...,
        ge=0,
        description="Number of matching chunks for this source",
        json_schema_extra={"example": 2},
    )
    chunks: List[ArtifactSearchChunk] = Field(default_factory=list, description="Matched chunks for this source")


class ArtifactSearchResponse(BaseModel):
    """Response for GET /api/v1/artifacts/search."""

    items: List[ArtifactSearchHit] = Field(default_factory=list, description="Source artifacts ranked by retrieval score")
    query: str = Field(
        ...,
        description="Search query that produced these hits",
        json_schema_extra={"example": "refund policy"},
    )
    scope: str = Field(
        ...,
        description="Resolved retrieval scope: conversation, principal, or project",
        json_schema_extra={"example": "motet"},
    )
    skipped: bool = Field(
        default=False,
        description="True when artifact RAG is off or retrieval was skipped",
        json_schema_extra={"example": False},
    )
    reason: Optional[str] = Field(
        default=None,
        description="Skip or empty-result reason when applicable",
        json_schema_extra={"example": "artifact_rag_disabled"},
    )
    chunk_count: int = Field(
        default=0,
        ge=0,
        description="Total matching chunks before grouping",
        json_schema_extra={"example": 2},
    )
    hybrid_enabled: Optional[bool] = Field(
        default=None,
        description="Whether hybrid vector/keyword scoring ran for this query",
        json_schema_extra={"example": True},
    )


class ArtifactBulkDeleteResponse(BaseModel):
    """Response model for scoped bulk artifact deletion."""

    status: Literal["deleted"] = Field(default="deleted", description="Bulk delete outcome")
    deleted_count: int = Field(..., ge=0, description="Number of artifacts successfully deleted")
    failed_count: int = Field(..., ge=0, description="Number of artifacts that could not be deleted")

class ArtifactUploadResponse(BaseModel):
    """Response model for a successful artifact upload."""
    artifact_id: str = Field(..., description="Unique identifier of the uploaded artifact")
    filename: str = Field(..., description="Original filename of the uploaded file")
    content_type: str = Field(..., description="MIME type of the uploaded file")
    bytes: int = Field(..., description="Size of the uploaded file in bytes")
    kind: ArtifactKind = Field(..., description="Classification of the artifact")


IndexingStatusSummary = Literal[
    "indexed",
    "ready_not_indexed",
    "awaiting_derivation",
    "prep_pending",
    "prep_running",
    "prep_partial",
    "prep_failed",
    "indexing_disabled",
    "index_unavailable",
    "unsupported_kind",
    "missing_source_link",
]


class ArtifactIndexingStatusItem(BaseModel):
    """Per-artifact preparation/indexing status for ops / management UI."""

    artifact_id: str = Field(..., description="Artifact this row describes")
    artifact_rag_globally_enabled: bool = Field(
        ...,
        description="Whether MOTET_ARTIFACT_RAG_ENABLED is on for this server (gates retrieval + indexing)",
    )
    source_artifact_id: Optional[str] = Field(default=None, description="Source artifact id used in chunk keys")
    derived_sets: List[DerivedSetStatus] = Field(default_factory=list, description="Prepared derived/indexed sets")
    indexing_enabled: bool = Field(True, description="Whether this artifact source is eligible for text chunk indexing")
    chunks_by_strategy: Dict[str, int] = Field(default_factory=dict, description="Indexed chunk counts by strategy")
    total_chunks_indexed: int = Field(0, ge=0, description="Total indexed chunk count for the source artifact")
    summary: IndexingStatusSummary = Field(..., description="Coarse status for display")
    detail: Optional[str] = Field(default=None, description="Optional human-readable explanation")


class ArtifactIndexingBulkStatusResponse(BaseModel):
    """Response for GET /api/v1/artifacts/indexing-status."""

    items: List[ArtifactIndexingStatusItem] = Field(
        default_factory=list,
        description="Status per requested id (404s omitted)",
    )


class ArtifactReindexResponse(BaseModel):
    """Response for POST /api/v1/artifacts/{artifact_id}/reindex."""

    command_type: str = Field(default="core.prepare_artifact_index", description="Command executed")
    task_id: str = Field(..., description="Task id for this execution")
    status: Literal["queued", "running", "success", "error"] = Field(..., description="Reindex task status")
    strategy_id: Optional[str] = Field(default=None, description="Preparation strategy selected or requested")
    strategy_version: Optional[str] = Field(default=None, description="Preparation strategy version")
    prep_decision_source: Optional[Literal["dispatch", "planner"]] = Field(default=None, description="Preparation decision source")
    cache_hit: Optional[bool] = Field(default=None, description="Whether reindex reused existing prepared chunks")
    derived_artifact_ids: List[str] = Field(default_factory=list, description="Derived/enrichment artifacts used or produced")
    result: Optional[Any] = Field(default=None, description="Command execution payload when complete")
    error: Optional[str] = Field(default=None, description="Error message when status is error")


class ArtifactReindexTaskStatusResponse(BaseModel):
    """Response for GET /api/v1/artifacts/reindex-tasks/{task_id}."""

    command_type: str = Field(default="core.prepare_artifact_index", description="Command executed")
    task_id: str = Field(..., description="Task id for this execution")
    artifact_id: str = Field(..., description="Requested artifact id")
    source_artifact_id: str = Field(..., description="Source artifact id")
    derived_artifact_ids: List[str] = Field(default_factory=list, description="Derived/enrichment artifacts used or produced")
    strategy_id: Optional[str] = Field(default=None, description="Preparation strategy selected or requested")
    strategy_version: Optional[str] = Field(default=None, description="Preparation strategy version")
    prep_decision_source: Optional[Literal["dispatch", "planner"]] = Field(default=None, description="Preparation decision source")
    cache_hit: Optional[bool] = Field(default=None, description="Whether reindex reused existing prepared chunks")
    status: Literal["queued", "running", "success", "error"] = Field(..., description="Task status")
    result: Optional[Any] = Field(default=None, description="Command execution payload when complete")
    error: Optional[str] = Field(default=None, description="Error message when status is error")


class ArtifactIndexingPolicyRequest(BaseModel):
    """Request for PATCH /api/v1/artifacts/{artifact_id}/indexing-policy."""

    indexing_enabled: bool = Field(..., description="Whether this artifact source is eligible for chunk indexing")
    disable_strategies: Optional[List[str]] = Field(default=None, description="Preparation strategy IDs to disable")


class ArtifactIndexingPolicyResponse(BaseModel):
    """Response for PATCH /api/v1/artifacts/{artifact_id}/indexing-policy."""

    artifact_id: str = Field(..., description="Requested artifact id")
    source_artifact_id: str = Field(..., description="Source artifact id whose policy was updated")
    indexing_enabled: bool = Field(..., description="Current text chunk indexing eligibility")
    disable_strategies: List[str] = Field(default_factory=list, description="Disabled preparation strategies")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Updated artifact metadata")


class ArtifactMetadataPatchRequest(BaseModel):
    """Request for PATCH /api/v1/artifacts/{artifact_id}/metadata."""

    metadata: Dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary artifact metadata fields to merge into the existing metadata bag.",
        json_schema_extra={"example": {"memo_asset_id": "draft_123", "source": "memo"}},
    )
    artifact_tags: Optional[List[str]] = Field(
        default=None,
        description=(
            "Optional artifact tags to store under metadata.artifact_tags. "
            "Use for retrieval labels, AI observations, and other filterable concepts."
        ),
        json_schema_extra={"example": ["jersey", "signed", "game-used"]},
    )
    merge_artifact_tags: bool = Field(
        default=True,
        description="When true, append artifact_tags to existing tags instead of replacing them.",
        json_schema_extra={"example": True},
    )


class ArtifactPrepStrategyItem(BaseModel):
    """Registered preparation strategy visible to artifact management clients."""

    strategy_id: str = Field(..., description="Preparation strategy ID")
    strategy_version: str = Field(..., description="Preparation strategy version")
    manifest: Dict[str, Any] = Field(default_factory=dict, description="Strategy manifest")
    component: str = Field(..., description="The component the strategy's tool belongs to, which decides where it runs", json_schema_extra={"example": "core"})


class ArtifactPrepStrategiesResponse(BaseModel):
    """Response for GET /api/v1/artifacts/preparation/strategies."""

    items: List[ArtifactPrepStrategyItem] = Field(default_factory=list, description="Registered preparation strategies")


class ArtifactPrepPlanRequest(BaseModel):
    """Dry-run preparation planning request."""

    content_type: str = Field(default="application/octet-stream", description="Artifact MIME type")
    extension: Optional[str] = Field(default=None, description="Optional extension including leading dot")
    filename: Optional[str] = Field(default=None, description="Optional filename")
    kind: ArtifactKind = Field(default=ArtifactKind.USER_UPLOAD, description="Artifact kind")
    bytes: int = Field(default=0, ge=0, description="Payload size in bytes")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Artifact metadata sample")
    prep_hints: ArtifactPrepHints = Field(default_factory=ArtifactPrepHints, description="Preparation hints")
    include_planner: bool = Field(default=False, description="Reserved for future cold-path planner calls")


class ArtifactPrepPlanResponse(BaseModel):
    """Dry-run preparation plan response."""

    prep_decision_source: Literal["dispatch", "planner"] = Field(..., description="Decision source")
    plan: Dict[str, Any] = Field(default_factory=dict, description="Canonical ArtifactPrepPlan")
    diagnostics: List[str] = Field(default_factory=list, description="Selection diagnostics")


# --- Derived-text chunk indexing status helpers (ADR-0063) ---


_REINDEX_TASK_TTL_SECONDS = 24 * 60 * 60


def _compute_indexing_status_item(
    *,
    artifact_id: str,
    meta: ArtifactMetadata,
    store: ArtifactStoreProtocol,
    artifact_rag_enabled: bool,
    tenant_id: str,
    principal_id: Optional[str],
    project_id: Optional[str],
) -> ArtifactIndexingStatusItem:
    source_id, derived_id, role = resolve_source_and_derived(
        store,
        meta,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    policy_meta = meta
    if source_id and source_id != meta.id:
        source_meta = store.get_metadata(
            source_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
        )
        if source_meta:
            policy_meta = source_meta
    indexing_enabled = metadata_allows_indexing(policy_meta.metadata)
    chunks_by_strategy: Dict[str, int] = {}
    chunk_count_error: Optional[str] = None
    if source_id and tenant_id:
        try:
            from ....core.rag.repository import ArtifactChunkRepository

            repo = ArtifactChunkRepository()
            chunks_by_strategy = repo.count_source_chunks_by_strategy(tenant_id=tenant_id, source_artifact_id=source_id)
        except Exception as e:
            chunk_count_error = str(e)
            logger.warning(
                "artifact_indexing_status_chunk_count_failed",
                error=str(e),
                source_artifact_id=source_id,
                exc_info=True,
            )

    total_chunks = sum(chunks_by_strategy.values())
    md = policy_meta.metadata or {}
    versions = md.get("prep_strategy_versions") or {}
    states = md.get("prep_state_by_strategy") or {}
    derived_sets: List[DerivedSetStatus] = []
    strategy_ids = set(chunks_by_strategy.keys()) | {str(k) for k in versions.keys()} | {str(k) for k in states.keys()}
    for strategy_id in sorted(strategy_ids):
        sid = str(strategy_id)
        count = int(chunks_by_strategy.get(sid, 0))
        prep_state = str(states.get(sid) or "prep_complete")
        confidence = 0.6 if prep_state == "prep_partial" else 1.0
        derived_sets.append(
            DerivedSetStatus(
                strategy_id=sid,
                strategy_version=str(versions.get(sid, "")) or "unknown",
                derived_artifact_ids=[derived_id] if derived_id else [],
                chunks_indexed=count,
                prep_state=cast(ArtifactPrepState, prep_state),
                confidence=confidence,
            )
        )
    detail: Optional[str] = None
    if role == "unsupported":
        if meta.kind == ArtifactKind.DERIVED_TEXT and not meta.source_artifact_id:
            summary: IndexingStatusSummary = "missing_source_link"
            detail = "Derived text artifact has no source_artifact_id"
        else:
            summary = "unsupported_kind"
            detail = f"Kind {meta.kind} is not used as a text chunk index source"
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=total_chunks,
            summary=summary,
            detail=detail,
        )

    if not indexing_enabled:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=False,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=total_chunks,
            summary="indexing_disabled",
            detail="Chunk indexing is disabled for this artifact",
        )

    if chunk_count_error:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy={},
            total_chunks_indexed=0,
            summary="index_unavailable",
            detail=f"Could not read chunk index status: {chunk_count_error}",
        )

    prep_states = {item.prep_state for item in derived_sets}
    if "prep_running" in prep_states:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=total_chunks,
            summary="prep_running",
            detail="Artifact preparation is currently running",
        )

    if "prep_partial" in prep_states and total_chunks > 0:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=total_chunks,
            summary="prep_partial",
            detail="Artifact was indexed through a fallback or partial preparation path",
        )

    if "prep_failed" in prep_states and total_chunks == 0:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=0,
            summary="prep_failed",
            detail="Artifact preparation failed before chunks were indexed",
        )

    if "prep_pending" in prep_states and total_chunks == 0:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=0,
            summary="prep_pending",
            detail="Artifact preparation is pending",
        )

    if total_chunks > 0:
        return ArtifactIndexingStatusItem(
            artifact_id=artifact_id,
            artifact_rag_globally_enabled=artifact_rag_enabled,
            source_artifact_id=source_id,
            derived_sets=derived_sets,
            indexing_enabled=indexing_enabled,
            chunks_by_strategy=chunks_by_strategy,
            total_chunks_indexed=total_chunks,
            summary="indexed",
            detail=None,
        )

    if not artifact_rag_enabled:
        detail = "Chunks not indexed; enable MOTET_ARTIFACT_RAG_ENABLED or use Reindex after enabling"
    elif role == "derived_text" and not source_id:
        detail = "Derived text artifact has no source linkage"
    elif not derived_id and meta.kind == ArtifactKind.DERIVED_TEXT:
        detail = "Derived artifact is not linked to a source artifact"
    else:
        detail = "Artifact is ready but not indexed yet; use Reindex or wait for preparation hook"

    return ArtifactIndexingStatusItem(
        artifact_id=artifact_id,
        artifact_rag_globally_enabled=artifact_rag_enabled,
        source_artifact_id=source_id,
        derived_sets=derived_sets,
        indexing_enabled=indexing_enabled,
        chunks_by_strategy=chunks_by_strategy,
        total_chunks_indexed=0,
        summary="ready_not_indexed",
        detail=detail,
    )


def _store_reindex_task_state(task_id: str, state: Dict[str, Any]) -> None:
    """Persist lightweight reindex task state for Manage UI polling."""

    try:
        from ....core.distributed.redis_manager import get_sync_redis_client

        client = get_sync_redis_client("artifact_reindex_tasks")
        import json

        client.setex(
            f"artifact_reindex_task:{task_id}",
            _REINDEX_TASK_TTL_SECONDS,
            json.dumps(state, ensure_ascii=False, default=str),
        )
    except Exception as e:
        logger.warning("artifact_reindex_task_state_store_failed", task_id=task_id, error=str(e), exc_info=True)


def _load_reindex_task_state(task_id: str) -> Optional[Dict[str, Any]]:
    """Load lightweight reindex task state."""

    try:
        from ....core.distributed.redis_manager import get_sync_redis_client

        client = get_sync_redis_client("artifact_reindex_tasks")
        raw = client.get(f"artifact_reindex_task:{task_id}")
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        import json

        data = json.loads(str(raw))
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning("artifact_reindex_task_state_load_failed", task_id=task_id, error=str(e), exc_info=True)
        return None


async def _run_reindex_job(task_id: str, command: Any, state: Dict[str, Any]) -> None:
    """Execute a reindex command in the background and update task state."""

    from ....core.workers import global_invoker

    running = {**state, "status": "running", "error": None, "result": None}
    _store_reindex_task_state(task_id, running)
    try:
        with work_to_finish():  # only this process writes how the job ended
            result = await asyncio.to_thread(global_invoker.execute_command, command)
        result_data = result.get("data") if isinstance(result, dict) else None
        metadata = {}
        if isinstance(result_data, dict):
            metadata = {
                "strategy_id": result_data.get("strategy_id") or running.get("strategy_id"),
                "strategy_version": result_data.get("strategy_version") or running.get("strategy_version"),
                "prep_decision_source": result_data.get("prep_decision_source") or running.get("prep_decision_source"),
                "cache_hit": result_data.get("cache_hit"),
                "derived_artifact_ids": result_data.get("derived_artifact_ids") or running.get("derived_artifact_ids") or [],
            }
        _store_reindex_task_state(task_id, {**running, **metadata, "status": "success", "result": result})
    except Exception as e:
        logger.error("artifact_reindex_job_failed", task_id=task_id, error=str(e), exc_info=True)
        _store_reindex_task_state(task_id, {**running, "status": "error", "error": str(e)})


# --- Endpoints ---

def _resolve_artifact_scope(
    principal: Principal,
    *,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> tuple[str, str, Optional[str]]:
    """
    Resolve artifact access scope.

    Normal users are always scoped to their own principal. A platform admin
    may pass tenant_id/project_id query params from the Manage UI scope
    selector; when it does, principal_id is omitted so the listing and the
    admin's changes cover every principal's artifacts. Opening one is not
    decided here: ``_readable_artifact`` asks the access check.
    """
    principal_project_id, principal_tenant_id, principal_id = get_principal_context(principal)
    has_scope_override = bool(tenant_id or project_id)
    if has_scope_override and not is_platform_admin(principal):
        raise HTTPException(status_code=403, detail="Artifact scope override needs the platform role")

    return (
        project_id or principal_project_id,
        require_tenant_access(principal, tenant_id) if tenant_id else principal_tenant_id,
        None if has_scope_override and is_platform_admin(principal) else principal_id,
    )


#: An access row's type for opening another person's file (metadata, preview, playback) ...
FILE_VIEW_ACTION = "api.file_view"
#: ... and for downloading it.
FILE_DOWNLOAD_ACTION = "api.file_download"


class ReadableArtifact(NamedTuple):
    """An artifact the caller may read: its metadata, where it lives, and what allowed the read."""

    meta: ArtifactMetadata
    tenant_id: str
    project_id: str
    basis: str


async def _readable_artifact(
    principal: Principal,
    artifact_id: str,
    *,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
    action: str = FILE_VIEW_ACTION,
    reason: Optional[str] = None,
    admin_scope: bool = False,
    share_counts: bool = True,
) -> ReadableArtifact:
    """An artifact the caller may read, its access row written.

    Looks the artifact up at project scope, whoever stored it, and asks the
    access check about its file (the source of a derived artifact): the
    caller's own, one shared with the project, or a case or ``reason`` the
    check accepts. Payload reads then run at project scope. An artifact no
    person owns is read by admins only. With ``admin_scope`` the tenant and
    project are the Manage scope an organization's admin may name;
    otherwise only a platform admin overrides the caller's own. Without
    ``share_counts`` (a delete) a project share gives no standing: only the
    owner, a case or a reason does.
    """
    from ....core.artifacts.project_files import file_item, project_metadata, source_of
    from ..shared.content_access import authorize_content_read

    if admin_scope:
        effective_tenant_id, effective_project_id = project_in_scope(principal, tenant_id, project_id)
    else:
        effective_project_id, effective_tenant_id, _ = _resolve_artifact_scope(
            principal, tenant_id=tenant_id, project_id=project_id)
    store = get_artifact_store()
    meta = await asyncio.to_thread(project_metadata, store, artifact_id, tenant_id=effective_tenant_id,
                                   project_id=effective_project_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    source = await asyncio.to_thread(source_of, store, meta, tenant_id=effective_tenant_id,
                                     project_id=effective_project_id)
    if not source.principal_id:
        if not is_tenant_admin(principal, effective_tenant_id):
            raise HTTPException(status_code=404, detail="Artifact not found")
        return ReadableArtifact(meta, effective_tenant_id, effective_project_id, "admin")
    item = file_item(source, tenant_id=effective_tenant_id, project_id=effective_project_id)
    if not share_counts:
        item = dataclasses.replace(item, shared=False)
    access = await authorize_content_read(principal, item, action=action, project_id=effective_project_id,
                                          reason=reason)
    return ReadableArtifact(meta, effective_tenant_id, effective_project_id, access.basis.value)


def _normalize_artifact_tags(values: Any) -> List[str]:
    """Return stable, non-empty artifact tag strings for metadata storage."""

    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, list):
        values = []
    return list(dict.fromkeys(str(value).strip() for value in values or [] if str(value).strip()))


_CONTAINS_SCAN_LIMIT = 500
_SEARCH_SNIPPET_CHARS = 280


def _unwrap_command_invoker_payload(result: Any) -> Dict[str, Any]:
    """Normalize ``global_invoker.execute_command`` return value to a payload dict."""
    if not isinstance(result, dict):
        return {}
    payload = result.get("result") if result.get("status") == "completed" else result
    return payload if isinstance(payload, dict) else {}


def _artifact_filename(item: Optional[ArtifactMetadata]) -> str:
    """Return the stored filename from artifact metadata, if any."""
    if item is None:
        return ""
    md = item.metadata or {}
    return str(md.get("filename") or md.get("original_filename") or "").strip()


def _artifact_matches_query(item: ArtifactMetadata, query: str) -> bool:
    """Return True when artifact id, kind, type, filename, tags, or conversation contain query."""
    needle = (query or "").strip().lower()
    if not needle:
        return True
    md = item.metadata or {}
    tags = md.get("artifact_tags") or []
    if isinstance(tags, str):
        tag_text = tags
    elif isinstance(tags, list):
        tag_text = " ".join(str(tag) for tag in tags)
    else:
        tag_text = ""
    kind_value = item.kind.value if isinstance(item.kind, ArtifactKind) else str(item.kind)
    haystack = " ".join(
        part
        for part in (
            item.id,
            kind_value,
            item.content_type,
            item.source_artifact_id or "",
            item.principal_id or "",
            _artifact_filename(item),
            str(md.get("conversation_id") or ""),
            tag_text,
        )
        if part
    ).lower()
    return needle in haystack


def _snippet_from_text(text: str, *, limit: int = _SEARCH_SNIPPET_CHARS) -> str:
    """Return a short display excerpt from retrieved chunk text."""
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)].rstrip() + "…"


def _resolve_artifact_search_scope(
    *,
    requested: Optional[str],
    conversation_id: Optional[str],
    has_admin_scope_override: bool,
) -> Literal["conversation", "principal", "project"]:
    """Resolve RAG retrieval scope for Manage / HTTP artifact search."""
    allowed = {"conversation", "principal", "project"}
    if requested and requested in allowed:
        if requested == "conversation" and not (conversation_id or "").strip():
            raise HTTPException(
                status_code=400,
                detail="conversation_id is required when scope is conversation",
            )
        return cast(Literal["conversation", "principal", "project"], requested)
    if (conversation_id or "").strip():
        return "conversation"
    if has_admin_scope_override:
        return "project"
    return "principal"


def _group_search_hits(
    chunks: List[Dict[str, Any]],
    *,
    store: ArtifactStoreProtocol,
    tenant_id: Optional[str],
    principal_id: Optional[str],
    project_id: Optional[str],
) -> List[ArtifactSearchHit]:
    """Group retrieved chunks by source artifact and hydrate store metadata."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        source_id = str(chunk.get("source_artifact_id") or "").strip()
        if not source_id:
            continue
        grouped.setdefault(source_id, []).append(chunk)

    hits: List[ArtifactSearchHit] = []
    for source_id, group in grouped.items():
        best = max(
            group,
            key=lambda row: float(row.get("hybrid_score") or row.get("similarity") or 0.0),
        )
        score = float(best.get("hybrid_score") or best.get("similarity") or 0.0)
        meta = store.get_metadata(
            source_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
        )
        filename = str(best.get("filename") or "").strip() or _artifact_filename(meta) or None
        mapped_chunks = [
            ArtifactSearchChunk(
                source_artifact_id=source_id,
                derived_artifact_id=str(row.get("derived_artifact_id") or "") or None,
                filename=str(row.get("filename") or "") or None,
                content_text=str(row.get("content_text") or ""),
                similarity=float(row.get("similarity") or 0.0),
                hybrid_score=float(row.get("hybrid_score") or 0.0),
                lexical_score=float(row.get("lexical_score") or 0.0),
                chunk_index=int(row["chunk_index"]) if row.get("chunk_index") is not None else None,
            )
            for row in group
        ]
        hits.append(
            ArtifactSearchHit(
                artifact_id=source_id,
                artifact=meta,
                filename=filename,
                score=score,
                snippet=_snippet_from_text(str(best.get("content_text") or "")),
                chunk_count=len(group),
                chunks=mapped_chunks,
            )
        )
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return hits


class ProjectFileShareRequest(BaseModel):
    """Request for POST /api/v1/artifacts/{artifact_id}/share."""

    shared: bool = Field(..., description="True shares the file with the project; False stops sharing it",
                         json_schema_extra={"example": True})


class ProjectFileShareResponse(BaseModel):
    """The file's share state after POST /api/v1/artifacts/{artifact_id}/share."""

    artifact_id: str = Field(..., description="The file (the source upload)", json_schema_extra={"example": "a1b2c3"})
    shared: bool = Field(..., description="Whether the file is shared with the project",
                         json_schema_extra={"example": True})
    shared_by: Optional[str] = Field(default=None, description="Who shared it", json_schema_extra={"example": "u-123"})
    shared_at: Optional[int] = Field(default=None, description="When it was shared (Unix seconds)",
                                     json_schema_extra={"example": 1792800000})


class PersonFile(BaseModel):
    """One file a person can use in the project: their own upload or a file shared with the project."""

    artifact_id: str = Field(..., description="The file's artifact id", json_schema_extra={"example": "a1b2c3"})
    file: str = Field(..., description="The file's name", json_schema_extra={"example": "handbook.pdf"})
    kind: str = Field(..., description="The file's kind as a person says it", json_schema_extra={"example": "PDF"})
    content_type: str = Field(..., description="MIME type", json_schema_extra={"example": "application/pdf"})
    bytes: int = Field(..., description="Size in bytes", json_schema_extra={"example": 182044})
    pages: Optional[int] = Field(default=None, description="Pages, when the indexed text has them",
                                 json_schema_extra={"example": 12})
    uploaded_at: float = Field(..., description="When it was uploaded (Unix time)",
                               json_schema_extra={"example": 1792800000.0})
    conversation_id: Optional[str] = Field(default=None, description="The conversation it was uploaded in",
                                           json_schema_extra={"example": "conv-123"})
    searchable: bool = Field(..., description="Whether the agent's search can find it yet",
                             json_schema_extra={"example": True})
    owned: bool = Field(..., description="Whether it is the caller's own file", json_schema_extra={"example": True})
    shared: bool = Field(..., description="Whether it is shared with the project", json_schema_extra={"example": False})
    owner_id: str = Field(..., description="Who uploaded it", json_schema_extra={"example": "u-123"})
    shared_by: Optional[str] = Field(default=None, description="Who shared it", json_schema_extra={"example": "u-123"})
    shared_at: Optional[int] = Field(default=None, description="When it was shared (Unix seconds)",
                                     json_schema_extra={"example": 1792800000})
    can_share: bool = Field(..., description="Whether the caller may share it now (the project's setting allows)",
                            json_schema_extra={"example": True})
    can_unshare: bool = Field(..., description="Whether the caller may stop sharing it",
                              json_schema_extra={"example": False})
    from_chat: bool = Field(default=False, description="A file someone's chat made (an image or a file a tool "
                                                       "wrote), shared with the project; search finds a text one once it is "
                                                       "indexed, never an image")


#: The most "From your chats" files the Files panel lists, newest first.
CHAT_FILES_LIMIT = 100


class ChatFile(BaseModel):
    """A file the caller's chats produced: an image generated for them, a screenshot or image a tool returned, or a
    file a tool wrote."""

    artifact_id: str = Field(..., description="Its artifact id", json_schema_extra={"example": "art-9"})
    file: str = Field(..., description="Its name", json_schema_extra={"example": "core_http_get_browser.png"})
    source: Literal["tool_result", "screenshot", "generated_image"] = Field(
        ..., description="A tool's file or image, a screenshot, or a generated image",
        json_schema_extra={"example": "screenshot"})
    tool_name: Optional[str] = Field(default=None, description="The tool that made it",
                                     json_schema_extra={"example": "core.http_get_browser"})
    kind: str = Field(..., description="What kind of file it is", json_schema_extra={"example": "PNG image"})
    content_type: str = Field(..., description="Its content type", json_schema_extra={"example": "image/png"})
    bytes: int = Field(..., description="Its size", json_schema_extra={"example": 392385})
    created_at: float = Field(..., description="When it was made (Unix seconds)")
    conversation_id: Optional[str] = Field(default=None, description="The chat it came from")
    shared: bool = Field(default=False, description="Whether it is shared with the project")
    shared_at: Optional[int] = Field(default=None, description="When it was shared (Unix seconds)",
                                     json_schema_extra={"example": 1792800000})
    can_share: bool = Field(default=False, description="Whether the caller may share it now (the project's setting "
                                                       "allows)")
    can_unshare: bool = Field(default=False, description="Whether the caller may stop sharing it")


class PersonFilesResponse(BaseModel):
    """The caller's files in the project and the project's shared files, newest first."""

    files: List[PersonFile] = Field(default_factory=list, description="Own files and project files, newest first")
    from_chats: List[ChatFile] = Field(
        default_factory=list,
        description="Files the caller's chats produced (generated images, screenshots, files tools wrote), newest first")
    file_sharing: str = Field(..., description="The project's setting: who may share files (members, admins, off)",
                              json_schema_extra={"example": "members"})
    can_share: bool = Field(..., description="Whether the caller may share their own files under the setting",
                            json_schema_extra={"example": True})
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict, description="Name and email of each owner and sharer the directory knows, by id")


def _project_file_setting(tenant_id: str, project_id: str) -> Any:
    from ....core.tenancy.tenant_registry import TenantRegistry

    return TenantRegistry().get_project(tenant_id, project_id).file_sharing


def _person_files(principal: Principal) -> Dict[str, Any]:
    """The caller's uploads and the project's shared files, with what the caller may do with each."""
    from ....core.artifacts.kind_labels import file_kind
    from ....core.artifacts.project_files import usable_files
    from ....core.tenancy.project_sharing import may_share, may_unshare
    from ..shared.auth import is_tenant_admin

    project_id, tenant_id, principal_id = get_principal_context(principal)
    setting = _project_file_setting(tenant_id, project_id)
    is_admin = is_tenant_admin(principal, tenant_id)
    usable, _index_unavailable = usable_files(get_artifact_store(), tenant_id=tenant_id, project_id=project_id,
                                              principal_id=str(principal_id or ""), limit=_PERSON_FILES_LIMIT)
    files: List[PersonFile] = []
    for f in usable:
        m, bag = f.meta, f.meta.metadata or {}
        if f.owned and f.from_chat:
            continue  # the caller's own file from a chat, shared or not, is listed under from_chats
        files.append(PersonFile(
            artifact_id=m.id, file=str(bag.get("filename") or m.id), kind=file_kind(m.content_type),
            content_type=m.content_type, bytes=int(m.bytes or 0), pages=getattr(f.indexed, "pages", 0) or None,
            uploaded_at=float(m.created_at or 0), conversation_id=str(bag.get("conversation_id") or "") or None,
            searchable=f.indexed is not None, owned=f.owned, shared=f.share is not None,
            owner_id=str(m.principal_id or ""), shared_by=str(f.share["by"]) if f.share else None,
            shared_at=int(f.share.get("at") or 0) if f.share else None,
            can_share=f.share is None and may_share(setting, is_owner=f.owned, is_admin=is_admin),
            can_unshare=f.share is not None and may_unshare(is_owner=f.owned, is_admin=is_admin),
            from_chat=f.from_chat,
        ))
    return {"tenant_id": tenant_id, "files": files, "file_sharing": setting.value,
            "can_share": may_share(setting, is_owner=True, is_admin=is_admin),
            "from_chats": _chat_files(tenant_id, project_id, str(principal_id or ""), setting=setting,
                                      is_admin=is_admin)}


def _chat_files(tenant_id: str, project_id: str, principal_id: str, *, setting: Any,
                is_admin: bool) -> List[ChatFile]:
    """The caller's own artifacts their chats produced, newest first (``motet.core.artifacts.sources.from_chats``),
    with whether each is shared and whether the caller may share it under the project's setting."""
    from ....core.artifacts.kind_labels import file_kind
    from ....core.artifacts.project_files import share_of
    from ....core.tenancy.project_sharing import may_share, may_unshare
    from ....core.artifacts.sources import artifact_source, from_chats, tool_name_of

    store = get_artifact_store()
    metas = [m for kind in (ArtifactKind.TOOL_ARTIFACT, ArtifactKind.GENERATED_IMAGE)
             for m in store.list(kind=kind, limit=CHAT_FILES_LIMIT * 3, tenant_id=tenant_id, principal_id=principal_id,
                                 project_id=project_id) if from_chats(m)]
    metas.sort(key=lambda m: float(m.created_at or 0), reverse=True)
    out: List[ChatFile] = []
    for m in metas[:CHAT_FILES_LIMIT]:
        bag = m.metadata or {}
        source = cast(Literal["tool_result", "screenshot", "generated_image"], artifact_source(m))
        tool = tool_name_of(m) if source != "generated_image" else ""
        share = share_of(m)
        out.append(ChatFile(artifact_id=m.id, file=str(bag.get("filename") or bag.get("path") or m.id), source=source,
                            tool_name=tool or None, kind=file_kind(m.content_type), content_type=m.content_type,
                            bytes=int(m.bytes or 0), created_at=float(m.created_at or 0),
                            conversation_id=str(bag.get("conversation_id") or "") or None,
                            shared=share is not None, shared_at=int(share.get("at") or 0) if share else None,
                            can_share=share is None and may_share(setting, is_owner=True, is_admin=is_admin),
                            can_unshare=share is not None and may_unshare(is_owner=True, is_admin=is_admin)))
    return out


@router.get(
    "/files",
    response_model=PersonFilesResponse,
    summary="List the caller's files and the project's shared files",
    responses={200: {"description": "The caller's files and the project's files, newest first"}},
)
async def list_person_files(principal: Principal = Depends(get_current_principal)) -> PersonFilesResponse:
    """The caller's uploads in their project and the files shared with the project, newest first, and the files
    the caller's own chats produced (``from_chats``: generated images, screenshots, files tools wrote).

    Each file says whether it is the caller's own, whether it is shared
    (and by whom), whether search can find it yet, and whether the caller
    may share or stop sharing it under the project's setting.
    """
    from ..shared.principals import resolve_principals

    listed = await asyncio.to_thread(_person_files, principal)
    ids = {f.owner_id for f in listed["files"]} | {f.shared_by for f in listed["files"] if f.shared_by}
    principals = await resolve_principals([listed["tenant_id"]], {i for i in ids if i})
    return PersonFilesResponse(files=listed["files"], from_chats=listed["from_chats"],
                               file_sharing=listed["file_sharing"], can_share=listed["can_share"], principals=principals)


#: The most uploads the admin listing returns, newest first ...
PEOPLE_FILES_LIMIT = 1000
#: ... and the most it reads to find them when searching by name or owner.
PEOPLE_FILES_SCAN_LIMIT = 5000
#: An access row's type for an admin deleting another person's file.
FILE_DELETE_ACTION = "api.file_delete"


PeopleFileSource = Literal["upload", "tool_result", "screenshot", "generated_image"]


class PeopleFile(BaseModel):
    """One file in the project as an admin sees it: what it is, where it came from and whose, never its tags,
    conversation, prompt or text."""

    artifact_id: str = Field(..., description="The file's artifact id", json_schema_extra={"example": "art-1"})
    file: str = Field(..., description="Its name", json_schema_extra={"example": "contract.pdf"})
    kind: str = Field(..., description="What kind of file it is", json_schema_extra={"example": "PDF"})
    content_type: str = Field(..., description="Its content type", json_schema_extra={"example": "application/pdf"})
    bytes: int = Field(..., description="Its size", json_schema_extra={"example": 18342})
    uploaded_at: float = Field(..., description="When it was uploaded (Unix seconds)",
                               json_schema_extra={"example": 1792800000.0})
    owner_id: str = Field(..., description="Whose it is (who uploaded it, or whose chat made it)",
                          json_schema_extra={"example": "u-123"})
    source: PeopleFileSource = Field(
        ..., description="Uploaded by the person, a tool's result or a screenshot from their chat, or an image "
                         "generated for them",
        json_schema_extra={"example": "upload"})
    tool_name: Optional[str] = Field(default=None, description="The tool that made it (tool results)",
                                     json_schema_extra={"example": "core.skill_shell"})
    shared: bool = Field(..., description="Whether it is shared with the project")
    owned: bool = Field(..., description="Whether it is the caller's own")


class PersonFileTotals(BaseModel):
    """One person's files in the project (uploads, tool results, generated images), counted."""

    owner_id: str = Field(..., description="Who uploaded them", json_schema_extra={"example": "u-123"})
    files: int = Field(..., description="How many", json_schema_extra={"example": 12})
    bytes: int = Field(..., description="Their total size", json_schema_extra={"example": 4718592})
    shared: int = Field(..., description="How many are shared with the project", json_schema_extra={"example": 3})


class PeopleFilesResponse(BaseModel):
    """Every upload in the project for an admin, or per-person totals when the organization's setting is off."""

    tenant_id: str = Field(..., description="The organization listed", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project listed", json_schema_extra={"example": "default"})
    mode: Literal["files", "totals"] = Field(..., description="files under with_reason; totals under off")
    admin_data_access: str = Field(..., description="The organization's setting", json_schema_extra={"example": "with_reason"})
    files: List[PeopleFile] = Field(default_factory=list, description="The uploads, newest first (mode files)")
    totals: List[PersonFileTotals] = Field(default_factory=list, description="Per person (mode totals)")
    truncated: bool = Field(False, description="Whether the project has more uploads than were read")
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict, description="Name and email of each owner the directory knows, by id")


def _people_file(m: ArtifactMetadata, caller_id: str) -> PeopleFile:
    """A listing row from what the metadata may show: never its tags, conversation, prompt or other fields."""
    from ....core.artifacts.kind_labels import file_kind
    from ....core.artifacts.project_files import share_of

    from ....core.artifacts.sources import artifact_source, tool_name_of

    bag = m.metadata or {}
    source = cast(PeopleFileSource, artifact_source(m))
    tool = tool_name_of(m) if source in ("tool_result", "screenshot") else ""
    name = str(bag.get("filename") or (f"{tool} result" if tool else m.id))
    owner = str(m.principal_id or "")
    return PeopleFile(artifact_id=m.id, file=name, kind=file_kind(m.content_type), content_type=m.content_type,
                      bytes=int(m.bytes or 0), uploaded_at=float(m.created_at or 0), owner_id=owner, source=source,
                      tool_name=tool or None, shared=share_of(m) is not None, owned=owner == caller_id)


def _people_files(tenant_id: str, project_id: str, caller_id: str, *, q: str, owner_id: Optional[str],
                  source: Optional[str] = None) -> Dict[str, Any]:
    from ....core.artifacts.project_files import share_of
    from ....core.tenancy.admin_data_access import AdminDataAccess
    from ....core.tenancy.tenant_registry import TenantRegistry

    setting = TenantRegistry().get_tenant(tenant_id).admin_data_access
    needle = q.strip().lower()
    scan = PEOPLE_FILES_SCAN_LIMIT if (needle or owner_id) else PEOPLE_FILES_LIMIT
    from ....core.artifacts.sources import PERSON_ARTIFACT_KINDS, artifact_source

    store = get_artifact_store()
    metas = [m for k in PERSON_ARTIFACT_KINDS for m in store.list(kind=k, limit=scan + 1, tenant_id=tenant_id,
                                                                  principal_id=None, project_id=project_id)]
    if source:
        metas = [m for m in metas if artifact_source(m) == source]
    metas.sort(key=lambda m: float(m.created_at or 0), reverse=True)
    truncated = len(metas) > scan
    metas = metas[:scan]
    if owner_id:
        metas = [m for m in metas if str(m.principal_id or "") == owner_id]
    if setting is AdminDataAccess.OFF:
        totals: Dict[str, PersonFileTotals] = {}
        for m in metas:
            owner = str(m.principal_id or "")
            row = totals.setdefault(owner, PersonFileTotals(owner_id=owner, files=0, bytes=0, shared=0))
            row.files += 1
            row.bytes += int(m.bytes or 0)
            row.shared += 1 if share_of(m) is not None else 0
        return {"mode": "totals", "admin_data_access": setting.value, "totals": sorted(
            totals.values(), key=lambda t: -t.files), "truncated": truncated}
    files = [f for f in (_people_file(m, caller_id) for m in metas) if not needle or needle in f.file.lower()]
    truncated = truncated or len(files) > PEOPLE_FILES_LIMIT
    return {"mode": "files", "admin_data_access": setting.value, "files": files[:PEOPLE_FILES_LIMIT],
            "truncated": truncated}


@router.get(
    "/people-files",
    response_model=PeopleFilesResponse,
    summary="Every person's files in the project, for its admins",
    responses={
        200: {"description": "The uploads, or per-person totals when the organization's setting is off"},
        403: {"description": "Needs an admin of the organization"},
    },
)
async def list_people_files(
    q: Optional[str] = Query(None, description="Part of a file's name", json_schema_extra={"example": "contract"}),
    owner_id: Optional[str] = Query(None, description="Only this person's files"),
    source: Optional[PeopleFileSource] = Query(
        None, description="Only uploads, tool results, screenshots or generated images"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> PeopleFilesResponse:
    """For an admin: every person's files in the project (uploads, tool results from their chats, images generated
    for them) with name, owner, source (and tool), kind, size, date and shared state; never a generated image's
    prompt, a file's tags, conversation or text.

    Other people's private files are listed by name so an admin can find
    the one a case is about; opening one is ``POST /{id}/open`` (a case or
    a reason, recorded). Under the organization's ``off`` setting the
    listing is per-person totals only.
    """
    from ..shared.principals import resolve_principals

    tenant_id, project_id = admin_project_scope(principal, scope)
    listed = await asyncio.to_thread(_people_files, tenant_id, project_id, principal.id, q=q or "", owner_id=owner_id,
                                     source=source)
    owners = {f.owner_id for f in listed.get("files", [])} | {t.owner_id for t in listed.get("totals", [])}
    principals = await resolve_principals([tenant_id], {o for o in owners if o})
    return PeopleFilesResponse(**listed, tenant_id=tenant_id, project_id=project_id, principals=principals)


class AdminFileActionRequest(BaseModel):
    """An admin's open or delete of a file: a reason, unless an open case covers its owner."""

    reason: Optional[str] = Field(default=None, max_length=500, description="Why (5 to 500 characters); not needed inside "
                                  "a case that covers the file's owner",
                                  json_schema_extra={"example": "HR ticket 88: handing over the contract"})


class FileOpenResponse(BaseModel):
    """A file an admin opened: its metadata and a short-lived link to its content."""

    metadata: ArtifactMetadata = Field(..., description="The file's metadata")
    basis: str = Field(..., description="What allowed the open: owner, project_share, case or reason",
                       json_schema_extra={"example": "case"})
    content_url: str = Field(..., description="The file's content, inline, for a few minutes (a media src or a "
                             "download link)", json_schema_extra={"example": "/api/v1/artifacts/art-1/stream?token=..."})
    expires_in: int = Field(..., description="Seconds the link is good for", json_schema_extra={"example": 300})


@router.post(
    "/{artifact_id}/open",
    response_model=FileOpenResponse,
    summary="Open a file (admins: a case or a reason, recorded)",
    responses={
        200: {"description": "The metadata and a short-lived content link"},
        403: {"description": "A case or a reason is needed, or the organization's setting is off"},
        404: {"description": "Not found"},
        503: {"description": "The Audit row could not be written; nothing was opened"},
    },
)
async def open_artifact(
    artifact_id: str,
    body: AdminFileActionRequest = Body(default_factory=AdminFileActionRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FileOpenResponse:
    """Open a file through the access check: the caller's own, one shared with the project, or another person's
    inside an open case that covers them or with a reason. Every open but the owner's writes an access row first
    (``api.file_view``); the content link is good for a few minutes."""
    from ....core.artifacts.playback_tokens import mint_playback_token
    from ....core.config import get_config

    meta, tenant_id, project_id, basis = await _readable_artifact(
        principal, artifact_id, tenant_id=scope.tenant_id, project_id=scope.project_id, reason=body.reason,
        admin_scope=True)
    ttl_seconds = int(getattr(get_config(), "artifact_playback_token_ttl_seconds", 300))
    token = mint_playback_token(artifact_id=artifact_id, tenant_id=tenant_id, principal_id=None,
                                project_id=project_id, ttl_seconds=ttl_seconds)
    return FileOpenResponse(metadata=meta, basis=basis, expires_in=ttl_seconds,
                            content_url=f"/api/v1/artifacts/{artifact_id}/stream?token={token}")


@router.post(
    "/{artifact_id}/admin-delete",
    summary="Delete another person's file (admins: a case or a reason, recorded)",
    responses={
        200: {"description": "Deleted"},
        403: {"description": "A case or a reason is needed, or the organization's setting is off"},
        404: {"description": "Not found"},
        503: {"description": "The Audit row could not be written; nothing was deleted"},
    },
)
async def admin_delete_artifact(
    artifact_id: str,
    body: AdminFileActionRequest = Body(default_factory=AdminFileActionRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, str]:
    """Delete a file: the caller's own, or another person's inside a case that covers them or with a reason
    (``api.file_delete`` written first). Sharing a file with the project lets colleagues read it, never delete it."""
    _meta, tenant_id, project_id, _access = await _readable_artifact(
        principal, artifact_id, tenant_id=scope.tenant_id, project_id=scope.project_id, reason=body.reason,
        action=FILE_DELETE_ACTION, admin_scope=True, share_counts=False)
    deleted = await asyncio.to_thread(get_artifact_store().delete, artifact_id=artifact_id, tenant_id=tenant_id,
                                      principal_id=None, project_id=project_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return {"status": "deleted", "artifact_id": artifact_id}


def _start_shared_file_index(meta: ArtifactMetadata, *, tenant_id: str, project_id: str) -> None:
    """Start, in the background, the index run that makes a just-shared text file from a chat searchable."""
    from ....core.commands.builtin.rag import shared_file_index_command
    from ....core.workers import global_invoker

    command = shared_file_index_command(meta, tenant_id=tenant_id, project_id=project_id)
    if command is None:
        return

    async def _run() -> None:
        try:
            await asyncio.to_thread(global_invoker.execute_command, command)
        except Exception as e:
            logger.warning("shared_file_index_failed", tenant_id=tenant_id, artifact_id=meta.id, error=str(e),
                           error_type=type(e).__name__)

    asyncio.create_task(_run())


@router.post(
    "/{artifact_id}/share",
    response_model=ProjectFileShareResponse,
    summary="Share a file with the project, or stop sharing it",
    responses={
        200: {"description": "The file's share state"},
        403: {"description": "The caller may not share or stop sharing this file under the project's setting"},
        404: {"description": "No such file in the caller's project"},
    },
)
async def share_project_file(
    artifact_id: str,
    req: ProjectFileShareRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> ProjectFileShareResponse:
    """Share a file with the caller's project (everyone in the project can then search, read and list it),
    or stop sharing it.

    The owner shares their own file when the project's ``file_sharing`` is
    ``members``, or when it is ``admins`` and they are a tenant admin;
    nobody shares when it is ``off``. The owner or a tenant admin may stop
    sharing a file whatever the setting. Each change is recorded in the audit log.
    A text file from a chat is indexed for search once shared (in the
    background) and its chunks are dropped when it stops being shared.
    """
    from ....core.artifacts.project_files import FileShareError, share, share_of
    from ....core.security.principal_directory import principal_label
    from ..shared.auth import is_tenant_admin

    tenant_id, project_id = project_in_scope(principal, scope.tenant_id, scope.project_id)

    def _share() -> ArtifactMetadata:
        try:
            return share(get_artifact_store(), artifact_id, tenant_id=tenant_id, project_id=project_id,
                         actor_id=principal.id, shared=req.shared,
                         setting=_project_file_setting(tenant_id, project_id) if req.shared else None,
                         is_admin=is_tenant_admin(principal, tenant_id), side="api",
                         actor_name=principal_label(principal)[0] or principal_label(principal)[1])
        except FileShareError as e:
            raise HTTPException(status_code=_SHARE_ERROR_STATUS.get(e.code, 400), detail=str(e)) from e

    updated = await asyncio.to_thread(_share)
    if req.shared:
        _start_shared_file_index(updated, tenant_id=tenant_id, project_id=project_id)
    record = share_of(updated)
    return ProjectFileShareResponse(artifact_id=updated.id, shared=record is not None,
                                    shared_by=str(record["by"]) if record else None,
                                    shared_at=int(record.get("at") or 0) if record else None)


@router.get("", response_model=ArtifactListResponse)
async def list_artifacts(
    kind: Optional[ArtifactKind] = Query(None, description="Filter by artifact kind"),
    conversation_id: Optional[str] = Query(None, description="Filter by conversation ID"),
    source_artifact_id: Optional[str] = Query(
        None,
        description="Filter to derived artifacts for a given source artifact ID",
    ),
    q: Optional[str] = Query(
        None,
        description="Substring match on id, filename, kind, content type, tags, and conversation id",
        json_schema_extra={"example": "refunds.pdf"},
    ),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactListResponse:
    """
    List the caller's own artifacts in their project.

    Combine ``kind`` and ``source_artifact_id`` to discover derived artifacts
    (for example ``kind=derived_video_poster`` for a video upload's poster frame).
    Pass ``q`` for a contains match over the newest artifacts in scope. An
    admin's listing of everyone's uploads is ``GET /people-files``.
    """
    effective_project_id, effective_tenant_id, effective_principal_id = get_principal_context(principal)
    store = get_artifact_store()
    query = (q or "").strip()
    list_limit = _CONTAINS_SCAN_LIMIT if query else limit
    list_offset = 0 if query else offset
    items = store.list(
        kind=kind,
        conversation_id=conversation_id,
        source_artifact_id=source_artifact_id,
        limit=list_limit,
        offset=list_offset,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if source_artifact_id:
        expected = source_artifact_id.strip()
        items = [item for item in items if (item.source_artifact_id or "").strip() == expected]
    total: Optional[int] = None
    if query:
        items = [item for item in items if _artifact_matches_query(item, query)]
        total = len(items)
        items = items[offset : offset + limit]

    return ArtifactListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/search",
    response_model=ArtifactSearchResponse,
    summary="Search indexed artifact chunks",
    description=(
        "Semantic (hybrid) search over indexed artifact chunks. "
        "Uses the same retrieval path as agent artifact RAG. "
        "Conversation scope requires conversation_id; platform-admin tenant/project overrides use project scope."
    ),
    response_description="Source artifacts grouped from matching chunks",
    responses={
        200: {"description": "Search completed or skipped because artifact RAG is off"},
        400: {"description": "Conversation scope requested without conversation_id"},
        403: {"description": "Scope override without the platform role"},
        503: {"description": "Retrieval command failed or embeddings are unavailable"},
    },
)
async def search_artifacts(
    q: str = Query(..., min_length=1, description="Natural-language query for indexed artifact chunks"),
    top_k: int = Query(20, ge=1, le=50, description="Maximum chunks to retrieve before grouping"),
    conversation_id: Optional[str] = Query(None, description="Required when scope is conversation"),
    artifact_tags: Optional[List[str]] = Query(
        None,
        description="Optional artifact tags that narrow retrieval within the resolved scope",
    ),
    scope: Optional[Literal["conversation", "principal", "project"]] = Query(
        None,
        description="Optional explicit retrieval scope. Defaults from conversation_id or a platform-admin override.",
    ),
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactSearchResponse:
    """Search indexed artifact chunks and return source artifacts ranked by score."""
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="q is required")

    has_admin_scope_override = bool(tenant_id or project_id)
    resolved_scope = _resolve_artifact_search_scope(
        requested=scope,
        conversation_id=conversation_id,
        has_admin_scope_override=has_admin_scope_override and is_platform_admin(principal),
    )
    effective_project_id, effective_tenant_id, effective_principal_id = _resolve_artifact_scope(
        principal,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    _, _, caller_principal_id = get_principal_context(principal)
    command_principal_id = effective_principal_id or caller_principal_id

    from ....core.config import get_config

    cfg = get_config()
    if not bool(getattr(cfg, "artifact_rag_enabled", False)):
        return ArtifactSearchResponse(
            items=[],
            query=query,
            scope=resolved_scope,
            skipped=True,
            reason="artifact_rag_disabled",
            chunk_count=0,
        )

    from motet.core.commands.builtin.rag import rag_retrieve_context
    from motet.core.commands.command_data_classes import RagRetrieveContextData
    from ....core.workers import global_invoker

    global_invoker.initialize()
    command = rag_retrieve_context(
        task_id=str(uuid.uuid4()),
        conversation_id=(conversation_id or "").strip(),
        tenant_id=effective_tenant_id,
        principal_id=command_principal_id,
        project_id=effective_project_id,
        data=RagRetrieveContextData(
            query_text=query,
            scope=resolved_scope,
            conversation_id=(conversation_id or "").strip() or None,
            artifact_tags=_normalize_artifact_tags(artifact_tags) or None,
            top_k=top_k,
            token_budget=8000,
        ),
    )
    try:
        result = await asyncio.to_thread(global_invoker.execute_command, command)
    except Exception as exc:
        logger.error("Artifact search failed", query=content_shape(query), error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    payload = _unwrap_command_invoker_payload(result)
    if payload.get("status") == "error" or (
        isinstance(result, dict) and result.get("status") == "error"
    ):
        err = payload.get("error") or (result.get("error") if isinstance(result, dict) else {}) or {}
        msg = err.get("message", "Artifact search failed") if isinstance(err, dict) else str(err)
        logger.error("Artifact search command error", query=content_shape(query), error=msg)
        raise HTTPException(status_code=503, detail=msg)

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        data = {}
    if data.get("skipped"):
        return ArtifactSearchResponse(
            items=[],
            query=query,
            scope=resolved_scope,
            skipped=True,
            reason=str(data.get("reason") or "skipped"),
            chunk_count=0,
            hybrid_enabled=data.get("hybrid_enabled"),
        )

    raw_chunks = data.get("chunks") or []
    chunks = [chunk for chunk in raw_chunks if isinstance(chunk, dict)]
    store = get_artifact_store()
    hits = _group_search_hits(
        chunks,
        store=store,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    return ArtifactSearchResponse(
        items=hits,
        query=query,
        scope=resolved_scope,
        skipped=False,
        chunk_count=int(data.get("chunk_count") or len(chunks)),
        hybrid_enabled=data.get("hybrid_enabled"),
    )


@router.get(
    "/indexing-status",
    response_model=ArtifactIndexingBulkStatusResponse,
    summary="Bulk derived-text chunk indexing status",
    description=(
        "returns Valkey chunk index health for up to 80 artifacts. "
        "Unknown or inaccessible ids are omitted."
    ),
)
async def bulk_artifact_indexing_status(
    artifact_id: List[str] = Query(
        default_factory=list,
        description="Repeat query parameter once per artifact id (max 80)",
    ),
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactIndexingBulkStatusResponse:
    if len(artifact_id) > 80:
        raise HTTPException(
            status_code=400,
            detail="At most 80 artifact_id query parameters allowed",
        )
    effective_project_id, effective_tenant_id, effective_principal_id = _resolve_artifact_scope(
        principal,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    from ....core.config import get_config

    cfg = get_config()
    rag_enabled = bool(getattr(cfg, "artifact_rag_enabled", False))
    store = get_artifact_store()
    items: List[ArtifactIndexingStatusItem] = []
    seen: set[str] = set()
    for raw_id in artifact_id:
        aid = (raw_id or "").strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        meta = store.get_metadata(
            aid,
            tenant_id=effective_tenant_id,
            principal_id=effective_principal_id,
            project_id=effective_project_id,
        )
        if not meta:
            continue
        items.append(
            _compute_indexing_status_item(
                artifact_id=aid,
                meta=meta,
                store=store,
                artifact_rag_enabled=rag_enabled,
                tenant_id=effective_tenant_id,
                principal_id=effective_principal_id,
                project_id=effective_project_id,
            )
        )
    return ArtifactIndexingBulkStatusResponse(items=items)


@router.get(
    "/preparation/strategies",
    response_model=ArtifactPrepStrategiesResponse,
    summary="List artifact preparation strategies",
)
async def list_preparation_strategies(
    principal: Principal = Depends(get_current_principal),
) -> ArtifactPrepStrategiesResponse:
    if not is_platform_admin(principal):
        raise HTTPException(status_code=403, detail="Listing preparation strategies needs the platform role")
    from ....core.artifacts.preparation.strategies import ensure_builtin_prep_tools_registered
    from ....core.tools.registry import registry as tool_registry
    from ....core.workers.components import tool_component

    ensure_builtin_prep_tools_registered()
    items: List[ArtifactPrepStrategyItem] = []
    seen: set[str] = set()
    for tool_name, tool in sorted(tool_registry.list_items().items()):
        manifest = getattr(tool, "prep_manifest", None)
        if manifest is None:
            continue
        manifest_data = manifest.model_dump(mode="json") if hasattr(manifest, "model_dump") else dict(manifest)
        sid = str(manifest_data.get("strategy_id") or tool_name)
        if sid in seen:
            continue
        seen.add(sid)
        items.append(
            ArtifactPrepStrategyItem(
                strategy_id=sid,
                strategy_version=str(manifest_data.get("strategy_version") or ""),
                manifest=manifest_data,
                component=tool_component(tool.name),
            )
        )
    return ArtifactPrepStrategiesResponse(items=items)


@router.post(
    "/preparation/plan",
    response_model=ArtifactPrepPlanResponse,
    summary="Dry-run artifact preparation strategy selection",
)
async def plan_artifact_preparation(
    req: ArtifactPrepPlanRequest,
    principal: Principal = Depends(get_current_principal),
) -> ArtifactPrepPlanResponse:
    effective_project_id, effective_tenant_id, effective_principal_id = get_principal_context(principal)
    import time

    meta = ArtifactMetadata(
        id="dry-run",
        kind=req.kind,
        content_type=req.content_type,
        bytes=req.bytes,
        checksum_sha256="",
        created_at=time.time(),
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
        metadata={**req.metadata, **({"filename": req.filename} if req.filename else {})},
    )
    context = ArtifactPrepContext(
        artifact=meta,
        payload=b"",
        payload_info=ArtifactPayloadInfo(
            content_type=req.content_type,
            extension=req.extension,
            bytes=req.bytes,
            filename=req.filename,
        ),
        source_artifact_id=str(meta.id),
        artifact_tags=[],
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
        conversation_id="",
        role="user",
        hints=req.prep_hints,
        config={},
    )
    if req.include_planner:
        logger.info("artifact_prep_plan_include_planner_ignored", reason="planner_not_enabled")
    try:
        selection = ArtifactPrepSelector().select(context)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))
    return ArtifactPrepPlanResponse(
        prep_decision_source=selection.plan.prep_decision_source,
        plan=selection.plan.model_dump(mode="json"),
        diagnostics=selection.plan.diagnostics,
    )


class SeatArtifactCredentialsResponse(BaseModel):
    """Temporary S3 credentials for one tenant's artifact objects, issued to a seat for its vault lease."""

    access_key_id: str = Field(..., description="Temporary AWS access key id",
                               json_schema_extra={"example": "ASIAEXAMPLEKEYID"})
    secret_access_key: str = Field(..., description="Temporary AWS secret access key",
                                   json_schema_extra={"example": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"})
    session_token: str = Field(..., description="STS session token that goes with the key",
                               json_schema_extra={"example": "IQoJb3JpZ2luX2VjEXAMPLE"})
    expires_at: float = Field(..., description="When the credentials expire, Unix seconds",
                              json_schema_extra={"example": 1791220000.0})
    bucket: str = Field(..., description="The artifact bucket",
                        json_schema_extra={"example": "dev-ec2-artifacts-123456789012"})
    prefix: str = Field(..., description="The only key prefix the credentials reach: the tenant's objects",
                        json_schema_extra={"example": "artifacts/tenant/acme/"})


# Seats that run artifact commands: the ones that are Taskiq workers.
_ARTIFACT_SEAT_ROLES = TASKIQ_SEAT_ROLES


@router.post(
    "/seat-credentials",
    response_model=SeatArtifactCredentialsResponse,
    summary="Temporary credentials for a seat's tenant's artifact objects",
    responses={
        200: {"description": "Credentials scoped to the lease's tenant prefix"},
        401: {"description": "No valid seat lease"},
        403: {"description": "The lease is for a seat role that does not read artifacts"},
        404: {"description": "This platform issues no seat artifact credentials (no seat role or no S3 store)"},
        502: {"description": "STS refused the seat artifact role"},
    },
)
async def seat_artifact_credentials(
    principal: Principal = Depends(get_seat_lease_principal),
) -> SeatArtifactCredentialsResponse:
    """Issue a seat temporary S3 credentials that reach only its tenant's artifact objects.

    The seat is identified by its vault lease; the tenant is the lease's,
    never the request's. The credentials allow object get, put and delete
    under the tenant's prefix and listing with it, for at most an hour.
    """
    from ....core.artifacts.seat_credentials import SeatCredentialError, issue_seat_credentials
    from ....core.seat_config import seat_artifacts_by_lease

    claims = getattr(principal, "claims", None) or {}
    role = str(claims.get("seat_role") or "")
    seat_id = str(claims.get("seat_id") or "")
    if not seat_artifacts_by_lease():
        raise HTTPException(status_code=404, detail="This platform issues no seat artifact credentials")
    if role not in _ARTIFACT_SEAT_ROLES:
        logger.warning("seat_artifact_credentials_role_refused", seat_id=seat_id, seat_role=role)
        raise HTTPException(status_code=403, detail=f"A {role or 'unknown'} seat gets no artifact credentials")
    try:
        issued = await asyncio.to_thread(issue_seat_credentials, principal.tenant_id or "", seat_id=seat_id)
    except SeatCredentialError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return SeatArtifactCredentialsResponse(**issued)


@router.post(
    "/{artifact_id}/reindex",
    response_model=ArtifactReindexResponse,
    summary="Prepare and reindex chunks for an artifact",
    description=(
        "Runs core.prepare_artifact_index for the resolved source artifact and optional preparation strategy. "
        "Requires MOTET_ARTIFACT_RAG_ENABLED and workers with embedding capabilities."
    ),
)
async def reindex_artifact(
    artifact_id: str,
    wait: bool = Query(False, description="If true, block until indexing completes; default queues background work"),
    strategy_id: Optional[str] = Query(None, description="Optional preparation strategy ID override"),
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactReindexResponse:
    from ....core.config import get_config
    from motet.core.commands.command_type_registry import command_type_registry

    cfg = get_config()
    if not bool(getattr(cfg, "artifact_rag_enabled", False)):
        raise HTTPException(
            status_code=503,
            detail="Artifact chunk indexing is disabled (MOTET_ARTIFACT_RAG_ENABLED=false)",
        )

    effective_project_id, effective_tenant_id, effective_principal_id = _resolve_artifact_scope(
        principal,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    store = get_artifact_store()
    meta = store.get_metadata(
        artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if not meta:
        raise HTTPException(status_code=404, detail="Artifact not found")

    source_id, derived_id, role = resolve_source_and_derived(
        store,
        meta,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if role == "unsupported":
        raise HTTPException(
            status_code=400,
            detail="This artifact cannot be prepared/indexed",
        )
    if not source_id:
        raise HTTPException(status_code=400, detail="Could not resolve source artifact for indexing")
    policy_meta = meta
    if source_id != meta.id:
        source_meta = store.get_metadata(
            source_id,
            tenant_id=effective_tenant_id,
            principal_id=effective_principal_id,
            project_id=effective_project_id,
        )
        if source_meta:
            policy_meta = source_meta
    if not metadata_allows_indexing(policy_meta.metadata):
        raise HTTPException(status_code=409, detail="Chunk indexing is disabled for this artifact")

    conv = conversation_of(
        store,
        meta,
        source_id,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )

    reg = command_type_registry.get("core.prepare_artifact_index")
    if not reg or reg.data_class is None:
        raise HTTPException(status_code=500, detail="core.prepare_artifact_index is not registered")

    try:
        data_instance = reg.data_class.model_validate(
            {
                "source_artifact_id": source_id,
                "derived_artifact_id": derived_id,
                "strategy_id": strategy_id,
                "force_reindex": True,
            }
        )
    except Exception as ve:
        raise HTTPException(status_code=422, detail=f"Invalid index payload: {ve}")

    tenant_id_str = effective_tenant_id or (principal.tenant_id or "")
    principal_id_str = principal.id or ""
    project_id_str = (effective_project_id or principal.project_id or "") or "default"
    task_id = str(uuid.uuid4())
    impl = reg.implementation
    try:
        command = impl(
            task_id=task_id,
            conversation_id=conv,
            tenant_id=tenant_id_str,
            principal_id=principal_id_str,
            project_id=project_id_str,
            data=data_instance,
        )
    except TypeError:
        try:
            command = impl(task_id=task_id, conversation_id=conv, data=data_instance)
        except Exception as ce:
            raise HTTPException(status_code=500, detail=f"Failed to construct command: {ce}")

    state = {
        "command_type": "core.prepare_artifact_index",
        "task_id": task_id,
        "artifact_id": artifact_id,
        "source_artifact_id": source_id,
        "derived_artifact_ids": [derived_id] if derived_id else [],
        "strategy_id": strategy_id,
        "strategy_version": None,
        "prep_decision_source": None,
        "cache_hit": None,
        "tenant_id": effective_tenant_id,
        "project_id": effective_project_id,
        "principal_id": effective_principal_id,
        "status": "queued",
        "result": None,
        "error": None,
    }
    _store_reindex_task_state(task_id, state)

    if wait:
        try:
            await asyncio.wait_for(_run_reindex_job(task_id, command, state), timeout=300.0)
        except asyncio.TimeoutError:
            _store_reindex_task_state(task_id, {**state, "status": "error", "error": "Reindex timed out after 300s"})
            raise HTTPException(status_code=408, detail="Reindex timed out after 300s")
        latest = _load_reindex_task_state(task_id) or state
        result_payload = latest.get("result")
        result_data = result_payload.get("data") if isinstance(result_payload, dict) else None
        if isinstance(result_data, dict):
            latest = {
                **latest,
                "strategy_id": result_data.get("strategy_id") or latest.get("strategy_id"),
                "strategy_version": result_data.get("strategy_version") or latest.get("strategy_version"),
                "prep_decision_source": result_data.get("prep_decision_source") or latest.get("prep_decision_source"),
                "cache_hit": result_data.get("cache_hit"),
                "derived_artifact_ids": result_data.get("derived_artifact_ids") or latest.get("derived_artifact_ids") or [],
            }
            _store_reindex_task_state(task_id, latest)
        latest_status = str(latest.get("status") or "error")
        latest_strategy_id = latest.get("strategy_id")
        latest_strategy_version = latest.get("strategy_version")
        latest_decision_source = latest.get("prep_decision_source")
        latest_cache_hit = latest.get("cache_hit")
        latest_derived_ids = latest.get("derived_artifact_ids") or []
        latest_error = latest.get("error")
        return ArtifactReindexResponse(
            task_id=task_id,
            status=cast(Literal["queued", "running", "success", "error"], latest_status),
            strategy_id=str(latest_strategy_id) if latest_strategy_id is not None else None,
            strategy_version=str(latest_strategy_version) if latest_strategy_version is not None else None,
            prep_decision_source=cast(Optional[Literal["dispatch", "planner"]], latest_decision_source),
            cache_hit=latest_cache_hit if isinstance(latest_cache_hit, bool) else None,
            derived_artifact_ids=[str(item) for item in latest_derived_ids] if isinstance(latest_derived_ids, list) else [],
            result=latest.get("result"),
            error=str(latest_error) if latest_error is not None else None,
        )

    asyncio.create_task(_run_reindex_job(task_id, command, state))
    return ArtifactReindexResponse(
        task_id=task_id,
        status="queued",
        strategy_id=strategy_id,
        cache_hit=None,
        derived_artifact_ids=[derived_id] if derived_id else [],
    )


@router.get(
    "/reindex-tasks/{task_id}",
    response_model=ArtifactReindexTaskStatusResponse,
    summary="Get artifact text reindex task status",
)
async def get_reindex_task_status(
    task_id: str,
    principal: Principal = Depends(get_current_principal),
) -> ArtifactReindexTaskStatusResponse:
    state = _load_reindex_task_state(task_id)
    if not state:
        raise HTTPException(status_code=404, detail="Reindex task not found")
    _principal_project_id, _principal_tenant_id, principal_id = get_principal_context(principal)
    state_principal_id = state.get("principal_id")
    if state_principal_id and state_principal_id != principal_id and not is_platform_admin(principal):
        raise HTTPException(status_code=404, detail="Reindex task not found")
    store = get_artifact_store()
    meta = store.get_metadata(
        str(state.get("source_artifact_id") or ""),
        tenant_id=str(state.get("tenant_id") or ""),
        principal_id=None if is_platform_admin(principal) else principal_id,
        project_id=str(state.get("project_id") or "") or None,
    )
    if not meta:
        raise HTTPException(status_code=404, detail="Reindex task not found")
    return ArtifactReindexTaskStatusResponse.model_validate(state)


@router.patch(
    "/{artifact_id}/indexing-policy",
    response_model=ArtifactIndexingPolicyResponse,
    summary="Update artifact text indexing eligibility",
    responses={
        200: {"description": "Artifact indexing policy updated"},
        400: {"description": "Artifact cannot be configured for text chunk indexing"},
        403: {"description": "Scope override without the platform role"},
        404: {"description": "Artifact not found"},
        500: {"description": "Artifact metadata update failed"},
    },
)
async def update_artifact_indexing_policy(
    artifact_id: str,
    req: ArtifactIndexingPolicyRequest,
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactIndexingPolicyResponse:
    effective_project_id, effective_tenant_id, effective_principal_id = _resolve_artifact_scope(
        principal,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    store = get_artifact_store()
    meta = store.get_metadata(
        artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if not meta:
        raise HTTPException(status_code=404, detail="Artifact not found")
    source_id, _derived_id, role = resolve_source_and_derived(
        store,
        meta,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if role == "unsupported" or not source_id:
        raise HTTPException(status_code=400, detail="This artifact cannot be configured for text chunk indexing")

    patch_data: Dict[str, Any] = {
        "artifact_indexing_enabled": bool(req.indexing_enabled),
        "indexing_enabled": bool(req.indexing_enabled),
    }
    if req.disable_strategies is not None:
        patch_data["disable_strategies"] = list(dict.fromkeys(req.disable_strategies))
    updated = store.update_metadata(
        source_id,
        patch_data,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to update artifact indexing policy")
    if not req.indexing_enabled:
        try:
            from ....core.rag.repository import ArtifactChunkRepository

            repo = ArtifactChunkRepository()
            repo.delete_source_chunks(tenant_id=effective_tenant_id, source_artifact_id=source_id)
        except Exception as e:
            logger.warning(
                "artifact_indexing_policy_chunk_delete_failed",
                source_artifact_id=source_id,
                error=str(e),
                exc_info=True,
            )
    return ArtifactIndexingPolicyResponse(
        artifact_id=artifact_id,
        source_artifact_id=source_id,
        indexing_enabled=metadata_allows_indexing(updated.metadata),
        disable_strategies=list((updated.metadata or {}).get("disable_strategies") or []),
        metadata=updated.metadata or {},
    )


@router.patch(
    "/{artifact_id}/metadata",
    response_model=ArtifactMetadata,
    summary="Merge artifact metadata and tags",
    responses={
        200: {"description": "Artifact metadata updated"},
        403: {"description": "Scope override without the platform role"},
        404: {"description": "Artifact not found"},
        422: {"description": "Invalid metadata patch"},
        500: {"description": "Artifact metadata update failed"},
    },
)
async def update_artifact_metadata(
    artifact_id: str,
    req: ArtifactMetadataPatchRequest,
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactMetadata:
    """Merge custom metadata and artifact_tags into an existing artifact."""
    effective_project_id, effective_tenant_id, effective_principal_id = _resolve_artifact_scope(
        principal,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    store = get_artifact_store()
    meta = store.get_metadata(
        artifact_id=artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if not meta:
        raise HTTPException(status_code=404, detail="Artifact not found")

    patch_data: Dict[str, Any] = dict(req.metadata or {})
    if "artifact_tags" in patch_data:
        patch_data["artifact_tags"] = _normalize_artifact_tags(patch_data.get("artifact_tags"))
    if req.artifact_tags is not None:
        requested_tags = _normalize_artifact_tags(req.artifact_tags)
        if req.merge_artifact_tags:
            existing_tags = _normalize_artifact_tags((meta.metadata or {}).get("artifact_tags"))
            requested_tags = _normalize_artifact_tags([*existing_tags, *requested_tags])
        patch_data["artifact_tags"] = requested_tags

    if not patch_data:
        return meta

    updated = store.update_metadata(
        artifact_id,
        patch_data,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to update artifact metadata")
    return updated


@router.post(
    "",
    response_model=ArtifactUploadResponse,
    responses={
        503: {"description": "Upload unavailable (tenant waking, no worker, recovering); retry after Retry-After seconds"},
        504: {"description": "The upload command timed out"},
    },
)
async def upload_artifact(
    file: UploadFile = File(...),
    kind: ArtifactKind = Query(ArtifactKind.USER_UPLOAD, description="Kind of artifact"),
    conversation_id: Optional[str] = Query(None, description="Conversation ID to associate with this upload"),
    prep_hints: Optional[str] = Form(
        None,
        description="Optional JSON-encoded ArtifactPrepHints object for preparation strategy selection/enrichment.",
    ),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactUploadResponse:
    """
    Upload a new artifact (multipart/form-data).
    
    Optionally associates the artifact with a conversation_id for context tracking.
    """
    project_id, tenant_id, principal_id = get_principal_context(principal)
    upload_content_type = file.content_type or "application/octet-stream"
    max_video_bytes: Optional[int] = None
    if upload_content_type.startswith("video/"):
        from ....core.config import get_config

        cfg = get_config()
        max_video_bytes = int(getattr(cfg, "artifact_max_video_bytes", 536_870_912) or 536_870_912)
        # Cheap precheck from multipart metadata before buffering the body.
        declared_size = getattr(file, "size", None)
        if declared_size is not None and int(declared_size) > max_video_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Video upload exceeds maximum size of {max_video_bytes} bytes",
            )
    content = await file.read()
    if max_video_bytes is not None and len(content) > max_video_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Video upload exceeds maximum size of {max_video_bytes} bytes",
        )
    parsed_prep_hints: ArtifactPrepHints | None = None
    if prep_hints:
        try:
            import json

            parsed = json.loads(prep_hints)
            parsed_prep_hints = ArtifactPrepHints.model_validate(parsed)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"Invalid prep_hints JSON: {e}")

    # Centralized artifact creation + derivation trigger (ADR-0062)
    from motet.core.commands.builtin.artifacts import create_artifact
    from motet.core.commands.command_data_classes import CreateArtifactData
    from ....core.workers import global_invoker

    # Generate a task_id for the upload operation (create + optional derivation dispatch)
    task_id = str(uuid.uuid4())
    # Ensure conversation_id is a string (not None) for DistributedCommandContext
    # But pass the actual conversation_id (or None) to CreateArtifactData so it can be stored in metadata
    conv_id = conversation_id or ""

    logger.info(
        "upload_artifact_received",
        filename=file.filename,
        content_type=file.content_type,
        bytes=len(content),
        conversation_id=conversation_id,
        conv_id_for_command_context=conv_id,
        kind=str(kind.value),
        prep_hints=parsed_prep_hints.model_dump(exclude_none=True) if parsed_prep_hints else {},
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )

    create_cmd = create_artifact(
        task_id=task_id,
        conversation_id=conv_id,  # Must be string, not None for command context
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
        data=CreateArtifactData(
            payload=content,
            content_type=upload_content_type,
            kind=str(kind.value),
            filename=file.filename,
            conversation_id=conversation_id,  # Pass the actual conversation_id (can be None) for metadata storage
            prep_hints=parsed_prep_hints,
            trigger_derivations=True,
            image_derivation_names=["thumb", "base", "detail"],
        ),
    )

    logger.info(
        "upload_artifact_create_command_built",
        command_id=create_cmd.command_id,
        task_id=task_id,
        conversation_id=conversation_id,
        conv_id_for_command_context=conv_id,
        command_context_conversation_id=create_cmd.distributed_context.conversation_id,
    )

    from ..shared.errors import raise_for_dispatch_failure, raise_for_envelope_error
    from ....core.commands.public_errors import PublicErrorCode, envelope_error

    try:
        result = await asyncio.to_thread(global_invoker.execute_command, create_cmd)
    except Exception as e:
        # 503/504 with a code and retry hint (tenant waking, no worker, recovering).
        raise_for_dispatch_failure(e, operation="upload_artifact", task_id=task_id)
    failed = envelope_error(result)
    if failed is not None:
        raise_for_envelope_error(
            *failed, operation="upload_artifact", default=PublicErrorCode.INTERNAL_ERROR, task_id=task_id
        )

    # Extract artifact_id from ADR-0029 response
    from ....core.media.utils import extract_artifact_id_from_result
    try:
        artifact_id = extract_artifact_id_from_result(result)
    except ValueError as e:
        logger.error("artifact_upload_failed", error=str(e), result=result)
        raise HTTPException(status_code=500, detail="Artifact creation failed")

    return ArtifactUploadResponse(
        artifact_id=artifact_id,
        filename=file.filename or "unknown",
        content_type=file.content_type or "application/octet-stream",
        bytes=len(content),
        kind=kind,
    )

@router.get("/{artifact_id}/metadata", response_model=ArtifactMetadata)
async def get_artifact_metadata(
    artifact_id: str,
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> ArtifactMetadata:
    """
    Get metadata for an artifact the caller may read: their own, one shared with the project, or another
    person's through a case or a reason (recorded).
    """
    readable = await _readable_artifact(principal, artifact_id, tenant_id=tenant_id, project_id=project_id)
    return readable.meta


def _load_artifact_payload_bytes(
    store: Any,
    *,
    artifact_id: str,
    tenant_id: Optional[str],
    principal_id: Optional[str],
    project_id: Optional[str],
    range_header: Optional[str],
) -> tuple[bytes, ArtifactMetadata, int, dict[str, str]]:
    """Load artifact bytes, honoring HTTP Range when requested (ADR-0118)."""

    from ....core.artifacts.range_utils import ByteRangeError, parse_byte_range

    meta = store.get_metadata(
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    if not meta:
        raise HTTPException(status_code=404, detail="Artifact not found")

    total_size = int(meta.bytes or 0)
    extra_headers: dict[str, str] = {"Accept-Ranges": "bytes"}

    if range_header:
        try:
            start, end = parse_byte_range(range_header, total_size)
        except ByteRangeError as exc:
            raise HTTPException(
                status_code=416,
                detail=str(exc),
                headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes */{total_size}"},
            ) from exc
        chunk = store.get_range(
            artifact_id=artifact_id,
            start=start,
            end=end,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
        )
        if chunk is None:
            raise HTTPException(status_code=404, detail="Artifact payload missing")
        extra_headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
        return chunk, meta, 206, extra_headers

    payload = store.get(
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="Artifact payload missing")

    from ....core.artifacts.range_utils import artifact_payload_to_bytes

    try:
        data = artifact_payload_to_bytes(payload)
    except TypeError as exc:
        raise HTTPException(status_code=500, detail="Unsupported artifact payload type") from exc
    return data, meta, 200, extra_headers


# Full downloads of raw-format payloads stream in ranged chunks of this size so
# large videos never sit fully in API memory (ADR-0118).
_RAW_STREAM_CHUNK_BYTES = 8 * 1024 * 1024


def _artifact_payload_response(
    store: Any,
    *,
    artifact_id: str,
    tenant_id: Optional[str],
    principal_id: Optional[str],
    project_id: Optional[str],
    range_header: Optional[str],
    disposition: Literal["attachment", "inline"],
) -> StreamingResponse:
    """Serve an artifact payload with Range support and raw-format chunked streaming.

    Shared by download (attachment) and stream (inline playback) endpoints
    (ADR-0118). Callers are responsible for authentication/scope resolution.
    """
    if not range_header:
        meta = store.get_metadata(
            artifact_id=artifact_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
        )
        if not meta:
            raise HTTPException(status_code=404, detail="Artifact not found")
        total_size = int(meta.bytes or 0)
        if getattr(meta, "payload_format", "envelope") == "raw" and total_size > _RAW_STREAM_CHUNK_BYTES:
            filename = meta.metadata.get("filename", f"{artifact_id}.dat")

            def iter_ranged_chunks():
                offset = 0
                while offset < total_size:
                    chunk_end = min(offset + _RAW_STREAM_CHUNK_BYTES, total_size) - 1
                    chunk = store.get_range(
                        artifact_id=artifact_id,
                        start=offset,
                        end=chunk_end,
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        project_id=project_id,
                    )
                    if not chunk:
                        break
                    yield chunk
                    offset += len(chunk)

            return StreamingResponse(
                iter_ranged_chunks(),
                media_type=meta.content_type,
                headers={
                    "Content-Disposition": f'{disposition}; filename="{filename}"',
                    "Content-Length": str(total_size),
                    "Accept-Ranges": "bytes",
                },
            )

    payload, meta, status_code, extra_headers = _load_artifact_payload_bytes(
        store,
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
        range_header=range_header,
    )

    filename = meta.metadata.get("filename", f"{artifact_id}.dat")
    headers = {
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        **extra_headers,
    }

    def iterfile():
        yield payload

    return StreamingResponse(
        iterfile(),
        status_code=status_code,
        media_type=meta.content_type,
        headers=headers,
    )


@router.get("/{artifact_id}/download")
async def download_artifact(
    artifact_id: str,
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    range_header: Optional[str] = Header(default=None, alias="Range"),
    principal: Principal = Depends(get_current_principal),
):
    """
    Download the raw payload of an artifact the caller may read (see the metadata route).
    """
    _, effective_tenant_id, effective_project_id, _basis = await _readable_artifact(
        principal, artifact_id, tenant_id=tenant_id, project_id=project_id, action=FILE_DOWNLOAD_ACTION)
    store = get_artifact_store()
    return _artifact_payload_response(
        store,
        artifact_id=artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=None,
        project_id=effective_project_id,
        range_header=range_header,
        disposition="attachment",
    )


class PlaybackTokenResponse(BaseModel):
    """Response for POST /api/v1/artifacts/{artifact_id}/playback-token."""

    artifact_id: str = Field(..., description="Artifact this token grants streaming access to")
    token: str = Field(..., description="Short-lived signed playback token")
    expires_in: int = Field(..., description="Token lifetime in seconds", json_schema_extra={"example": 300})
    stream_url: str = Field(
        ...,
        description="Relative stream URL usable directly as a media element src",
        json_schema_extra={"example": "/api/v1/artifacts/art-1/stream?token=..."},
    )


@router.post(
    "/{artifact_id}/playback-token",
    response_model=PlaybackTokenResponse,
    responses={
        404: {"description": "Artifact not found or not accessible in the caller's scope"},
    },
)
async def create_playback_token(
    artifact_id: str,
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    principal: Principal = Depends(get_current_principal),
) -> PlaybackTokenResponse:
    """
    Mint a short-lived playback token for streaming this artifact.

    Browser media elements cannot attach Authorization headers, so authenticated
    clients exchange their credentials for a token bound to one artifact and the
    caller's resolved access scope, then point the media element at `stream_url`.
    """
    from ....core.artifacts.playback_tokens import mint_playback_token
    from ....core.config import get_config

    _, effective_tenant_id, effective_project_id, _basis = await _readable_artifact(
        principal, artifact_id, tenant_id=tenant_id, project_id=project_id)

    ttl_seconds = int(getattr(get_config(), "artifact_playback_token_ttl_seconds", 300))
    token = mint_playback_token(
        artifact_id=artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=None,
        project_id=effective_project_id,
        ttl_seconds=ttl_seconds,
    )
    return PlaybackTokenResponse(
        artifact_id=artifact_id,
        token=token,
        expires_in=ttl_seconds,
        stream_url=f"/api/v1/artifacts/{artifact_id}/stream?token={token}",
    )


@router.get(
    "/{artifact_id}/stream",
    responses={
        206: {"description": "Partial content for Range requests"},
        401: {"description": "Missing, invalid, or expired playback token"},
        404: {"description": "Artifact not found in the token's scope"},
    },
)
async def stream_artifact(
    artifact_id: str,
    token: str = Query(..., description="Playback token from POST /{artifact_id}/playback-token"),
    range_header: Optional[str] = Header(default=None, alias="Range"),
):
    """
    Stream an artifact inline using a playback token.

    Token-authenticated (no Authorization header) so it can be used directly as
    a `<video src>`. Access scope comes from the verified token claims; honors
    HTTP Range for seek/scrub like the download endpoint.
    """
    from ....core.artifacts.playback_tokens import PlaybackTokenError, verify_playback_token

    try:
        claims = verify_playback_token(token, artifact_id=artifact_id)
    except PlaybackTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    store = get_artifact_store()
    return _artifact_payload_response(
        store,
        artifact_id=artifact_id,
        tenant_id=claims.tenant_id,
        principal_id=claims.principal_id,
        project_id=claims.project_id,
        range_header=range_header,
        disposition="inline",
    )


@router.get("/{artifact_id}/preview")
async def preview_artifact(
    artifact_id: str,
    tenant_id: Optional[str] = Query(None, description="Platform-admin-only tenant scope override"),
    project_id: Optional[str] = Query(None, description="Platform-admin-only project scope override"),
    range_header: Optional[str] = Header(default=None, alias="Range"),
    principal: Principal = Depends(get_current_principal),
):
    """
    Preview an artifact the caller may read (see the metadata route) inline, for images, text and video.
    """
    _, effective_tenant_id, effective_project_id, _basis = await _readable_artifact(
        principal, artifact_id, tenant_id=tenant_id, project_id=project_id)
    store = get_artifact_store()
    payload, meta, status_code, extra_headers = _load_artifact_payload_bytes(
        store,
        artifact_id=artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=None,
        project_id=effective_project_id,
        range_header=range_header,
    )

    return FastAPIResponse(
        content=payload,
        status_code=status_code,
        media_type=meta.content_type,
        headers=extra_headers,
    )



@router.delete("", response_model=ArtifactBulkDeleteResponse)
async def delete_all_artifacts(
    principal: Principal = Depends(get_current_principal),
) -> ArtifactBulkDeleteResponse:
    """
    Delete all of the caller's own artifacts in their project.
    """
    from ....core.artifacts.deletion import delete_principal_artifacts

    effective_project_id, effective_tenant_id, effective_principal_id = get_principal_context(principal)
    deleted_count, failed_count = await asyncio.to_thread(
        delete_principal_artifacts, get_artifact_store(), tenant_id=effective_tenant_id,
        project_id=effective_project_id, principal_id=str(effective_principal_id or ""))
    logger.info(
        "artifacts_bulk_deleted",
        deleted_count=deleted_count,
        failed_count=failed_count,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    return ArtifactBulkDeleteResponse(
        deleted_count=deleted_count,
        failed_count=failed_count,
    )


@router.delete(
    "/from-chats",
    response_model=ArtifactBulkDeleteResponse,
    summary="Delete every file the caller's chats made",
    responses={200: {"description": "How many files were deleted and how many could not be"}},
)
async def delete_chat_files(
    principal: Principal = Depends(get_current_principal),
) -> ArtifactBulkDeleteResponse:
    """Delete every file the caller's chats made in their project (screenshots, generated images, files tools
    wrote), with what was derived from them. Uploads and the chats themselves stay; a shared one is removed for
    everyone in the project."""
    from ....core.artifacts.deletion import delete_chat_files as delete_files

    project_id, tenant_id, principal_id = get_principal_context(principal)
    deleted_count, failed_count = await asyncio.to_thread(
        delete_files, get_artifact_store(), tenant_id=tenant_id, project_id=project_id,
        principal_id=str(principal_id or ""))
    logger.info("chat_files_deleted", deleted_count=deleted_count, failed_count=failed_count, tenant_id=tenant_id,
                principal_id=principal_id, project_id=project_id)
    return ArtifactBulkDeleteResponse(deleted_count=deleted_count, failed_count=failed_count)


@router.delete(
    "/files",
    response_model=ArtifactBulkDeleteResponse,
    summary="Delete every file in the caller's Files panel",
    responses={200: {"description": "How many files were deleted and how many could not be"}},
)
async def delete_person_files(
    principal: Principal = Depends(get_current_principal),
) -> ArtifactBulkDeleteResponse:
    """Delete every file of the caller's in their project that their Files panel lists: uploads and the files their
    chats made, with what was derived from them. The chats and the data they keep for their tool calls stay; a
    shared file is removed for everyone in the project. Other people's files are never touched."""
    from ....core.artifacts.deletion import delete_person_files as delete_files

    project_id, tenant_id, principal_id = get_principal_context(principal)
    deleted_count, failed_count = await asyncio.to_thread(
        delete_files, get_artifact_store(), tenant_id=tenant_id, project_id=project_id,
        principal_id=str(principal_id or ""))
    logger.info("person_files_deleted", deleted_count=deleted_count, failed_count=failed_count, tenant_id=tenant_id,
                principal_id=principal_id, project_id=project_id)
    return ArtifactBulkDeleteResponse(deleted_count=deleted_count, failed_count=failed_count)


@router.delete("/{artifact_id}")
async def delete_artifact(
    artifact_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """
    Delete one of the caller's own artifacts. An admin deletes another person's file with
    ``POST /{artifact_id}/admin-delete`` (a case or a reason, recorded).
    """
    effective_project_id, effective_tenant_id, effective_principal_id = get_principal_context(principal)
    store = get_artifact_store()
    deleted = store.delete(
        artifact_id=artifact_id,
        tenant_id=effective_tenant_id,
        principal_id=effective_principal_id,
        project_id=effective_project_id,
    )
    
    if not deleted:
        raise HTTPException(status_code=404, detail="Artifact not found or access denied")
        
    return {"status": "deleted", "artifact_id": artifact_id}


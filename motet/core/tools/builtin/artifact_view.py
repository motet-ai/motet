"""
Motet - Artifact View Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Agent-facing tool that shows an image artifact, or a video artifact's
    poster and keyframes, to a vision model. Returns plain-text metadata
    plus staged_media artifact IDs; the agentic loop appends a synthetic
    user sidecar message carrying MediaParts before the next model call.
    Any other content type is answered ``unsupported`` with where to read
    it instead.

Dependencies:
    - pydantic for tool parameter schema validation
    - ToolRegistry for built-in tool registration
    - motet.artifact_store for tenant-scoped keyframe lookup
    - artifact_read.project_file_store: another person's file shared with the project

Usage:
    Tool call: core.artifact_view({"artifact_id": "video-1", "max_frames": 3})
    Tool call: core.artifact_view({"artifact_id": "slide-grid"})   # an image artifact, staged as it is

Notes:
    - Does not embed images in tool-result messages; sidecar delivery is loop-side.
    - Shows the person's own files and files shared with the project (an
      upload or an image from someone's chat); the model's image loading
      reads a shared image at project scope too.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ...artifacts import ArtifactKind
from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional
from motet.core.tools.builtin.artifact_read import project_file_store
from motet.core.tools.observation_media import media_part_dict

_DEFAULT_MAX_FRAMES = 4
_MAX_FRAMES_CAP = 8


class ArtifactViewParams(BaseModel):
    """Parameters for staging an image artifact or a video's keyframe images."""

    artifact_id: str = Field(..., description="Artifact ID of an image, or of a video whose frames to stage")
    timestamp_ms: Optional[int] = Field(
        default=None,
        ge=0,
        description="Video only: a timestamp in milliseconds; selects the nearest keyframe",
    )
    keyframe_index: Optional[int] = Field(
        default=None,
        ge=0,
        description="Video only: a zero-based keyframe index within the derived keyframe set",
    )
    max_frames: int = Field(
        default=_DEFAULT_MAX_FRAMES,
        ge=1,
        le=_MAX_FRAMES_CAP,
        description="Video only: the most keyframe images to stage (small cap)",
    )


def _timestamp_from_metadata(meta: Any) -> int:
    md = getattr(meta, "metadata", None) or {}
    for key in ("timestamp_ms", "time_ms", "t_ms"):
        raw = md.get(key)
        if raw is None:
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return int(md.get("index") or 0)


def _select_keyframes(
    keyframes: List[Any],
    *,
    timestamp_ms: Optional[int],
    keyframe_index: Optional[int],
    max_frames: int,
) -> List[Any]:
    ordered = sorted(keyframes, key=_timestamp_from_metadata)
    if not ordered:
        return []

    if keyframe_index is not None:
        idx = min(max(0, keyframe_index), len(ordered) - 1)
        return [ordered[idx]]

    if timestamp_ms is not None:
        nearest = min(ordered, key=lambda meta: abs(_timestamp_from_metadata(meta) - timestamp_ms))
        return [nearest]

    return ordered[:max_frames]


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Stage an image artifact, or a video's poster and keyframe artifact IDs, for sidecar multimodal delivery."""

    parsed = ArtifactViewParams(**(params or {}))
    motet = get_motet_context_optional()
    if motet is None:
        return {
            "status": "error",
            "error": "Motet context is required to view artifact frames",
        }

    artifact_store = getattr(motet, "artifact_store", None)
    if artifact_store is None:
        return {
            "status": "error",
            "error": "Artifact store is unavailable",
        }

    source_meta = artifact_store.get_metadata(parsed.artifact_id)
    if source_meta is None:
        # Another person's file shared with the project: read at project scope (the model's image loading
        # reads it the same way).
        shared_store = project_file_store(motet, parsed.artifact_id)
        if shared_store is not None:
            artifact_store = shared_store
            source_meta = artifact_store.get_metadata(parsed.artifact_id)
    if source_meta is None:
        return {
            "status": "not_found",
            "artifact_id": parsed.artifact_id,
            "message": f"Artifact '{parsed.artifact_id}' was not found in the current tenant scope.",
        }

    content_type = str(getattr(source_meta, "content_type", None) or "")
    if content_type.startswith("image/"):
        return {
            "status": "ok",
            "artifact_id": parsed.artifact_id,
            "frame_count": 1,
            "staged_media": [media_part_dict(parsed.artifact_id, content_type)],
            "message": f"Staged image artifact {parsed.artifact_id}.",
        }
    if content_type and not content_type.startswith("video/"):
        return {
            "status": "unsupported",
            "artifact_id": parsed.artifact_id,
            "message": (
                f"Artifact '{parsed.artifact_id}' is {content_type}; core.artifact_view shows images and video "
                "frames. Read text with core.artifact_read."
            ),
        }

    poster_meta = artifact_store.find_derived(
        source_artifact_id=parsed.artifact_id,
        kind=ArtifactKind.DERIVED_VIDEO_POSTER,
    )
    keyframe_metas = artifact_store.list(
        source_artifact_id=parsed.artifact_id,
        kind=ArtifactKind.DERIVED_VIDEO_KEYFRAME,
        limit=64,
    )
    selected = _select_keyframes(
        keyframe_metas,
        timestamp_ms=parsed.timestamp_ms,
        keyframe_index=parsed.keyframe_index,
        max_frames=parsed.max_frames,
    )

    frames: List[Any] = []  # (meta, timestamp in ms): the poster first when no frame was asked for
    if poster_meta is not None and parsed.timestamp_ms is None and parsed.keyframe_index is None:
        frames.append((poster_meta, 0))
    seen_ids = {str(meta.id) for meta, _ in frames}
    for meta in selected:
        frame_id = str(getattr(meta, "id", "") or "")
        if frame_id and frame_id not in seen_ids:
            seen_ids.add(frame_id)
            frames.append((meta, _timestamp_from_metadata(meta)))

    if not frames:
        return {
            "status": "not_ready",
            "artifact_id": parsed.artifact_id,
            "message": "No poster or keyframe images are available yet for this video artifact.",
        }

    timestamps = [str(t_ms) for _, t_ms in frames]
    return {
        "status": "ok",
        "artifact_id": parsed.artifact_id,
        "frame_count": len(frames),
        "timestamps_ms": timestamps,
        "staged_media": [media_part_dict(str(meta.id), getattr(meta, "content_type", None) or "image/jpeg")
                         for meta, _ in frames],
        "message": (
            f"Staged {len(frames)} frame(s) from artifact {parsed.artifact_id} "
            f"at {', '.join(timestamps)}ms."
        ),
    }


def _format_observation(result: Dict[str, Any]) -> str:
    status = result.get("status", "unknown")
    count = int(result.get("frame_count") or 0)
    return f"artifact_view(status={status}, frames={count})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.artifact_view",
        description=(
            "Look at an image artifact, or at a video artifact's poster and keyframes. Use it to see an image a "
            "tool made or kept (a rendered page, a chart, a screenshot) or a video's pixels (silent video, "
            "on-screen text, visual details). For a video pass source_artifact_id from attachment metadata, and "
            "optionally timestamp_ms or keyframe_index. Do not use it for an image the user attached, which is "
            "already in context, or for text documents: read those with core.artifact_read. Returns the staged "
            "images, which arrive on your next step, status not_ready when a video has no frames yet, or status "
            "unsupported for any other content type."
        ),
        func=run,
        tool_schema=ArtifactViewParams,
        category="artifacts",
        observation_formatter=_format_observation,
        default_timeout_seconds=20.0,
        suggested_max_calls=2,
        cost_class="medium",
        keywords=[
            "artifact",
            "video",
            "keyframe",
            "frame",
            "view",
            "visual",
            "image",
            "silent video",
            "artifact_id",
        ],
        presentation={"activity": "Looking at an image"},
    )


__all__ = ["ArtifactViewParams", "register", "run"]

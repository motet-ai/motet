"""
Motet - Attachment Content Parts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The pieces the attachment stage of the context pipeline uses to turn an
    uploaded file into message content: recognising images and videos (by
    content type, else by file extension), choosing an image derivation,
    finding a file's derived text or video transcript, adding a video's
    poster and keyframes, and writing an ``<attachment>`` text part (the
    derived text, the file's metadata while its text is not ready, or an
    image's label naming its artifact id).

Dependencies:
    - hashlib for the attachment text's content hash
    - motet.core.artifacts for artifact kinds
    - motet.core.media.derivation_policy for image derivation selection
    - motet.core.types for TextPart and MediaPart

Usage:
    from motet.core.orchestration.context.attachment_parts import is_image_attachment, inject_derived_text

    is_image, content_type = is_image_attachment("", "photo.jpg", artifact_id="a1", logger=logger)

Notes:
    - ``inject_derived_text`` cuts a text at ``max_chars`` (50,000 by
      default), takes the text when the caller has read it already, and
      skips a text already in the context by id or hash.
    - Lookups take a per-turn cache dict so one turn reads each file's
      derived artifacts once.
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional

from ...artifacts import ArtifactKind
from ...media.derivation_policy import get_derivation_kind, select_image_derivation
from ...types import MediaPart, TextPart


def is_image_attachment(
    content_type: str,
    filename: str,
    *,
    artifact_id: str,
    logger: Any,
) -> tuple[bool, str]:
    is_image = content_type.startswith("image/")
    if is_image or not filename:
        return is_image, content_type

    image_content_types_by_extension = {
        ".avif": "image/avif",
        ".bmp": "image/bmp",
        ".gif": "image/gif",
        ".heic": "image/heic",
        ".heif": "image/heif",
        ".jpeg": "image/jpeg",
        ".jpg": "image/jpeg",
        ".png": "image/png",
        ".svg": "image/svg+xml",
        ".webp": "image/webp",
    }
    lower_filename = filename.lower()
    matched_extension = next(
        (extension for extension in image_content_types_by_extension if lower_filename.endswith(extension)),
        None,
    )
    if matched_extension is None:
        return False, content_type

    if not content_type or content_type == "application/octet-stream":
        content_type = image_content_types_by_extension[matched_extension]
    logger.debug(
        "inferred_image_content_type",
        artifact_id=artifact_id,
        filename=filename,
        inferred_content_type=content_type,
    )
    return True, content_type

def is_video_attachment(
    content_type: str,
    filename: str,
    *,
    artifact_id: str,
    logger: Any,
) -> tuple[bool, str]:
    is_video = content_type.startswith("video/")
    if is_video or not filename:
        return is_video, content_type

    video_content_types_by_extension = {
        ".avi": "video/x-msvideo",
        ".m4v": "video/x-m4v",
        ".mkv": "video/x-matroska",
        ".mov": "video/quicktime",
        ".mp4": "video/mp4",
        ".mpeg": "video/mpeg",
        ".mpg": "video/mpeg",
        ".webm": "video/webm",
    }
    lower_filename = filename.lower()
    matched_extension = next(
        (extension for extension in video_content_types_by_extension if lower_filename.endswith(extension)),
        None,
    )
    if matched_extension is None:
        return False, content_type

    if not content_type or content_type == "application/octet-stream":
        content_type = video_content_types_by_extension[matched_extension]
    logger.debug(
        "inferred_video_content_type",
        artifact_id=artifact_id,
        filename=filename,
        inferred_content_type=content_type,
    )
    return True, content_type

def inject_video_keyframes(
    *,
    content_parts: List[Any],
    artifact_id: str,
    artifact_store: Any,
    injected_image_artifact_ids: set[str],
    max_keyframes: int,
    logger: Any,
) -> None:
    """Inject poster/keyframe images for transcript-less video attachments (ADR-0120 Phase 3)."""

    poster_meta = artifact_store.find_derived(
        source_artifact_id=artifact_id,
        kind=ArtifactKind.DERIVED_VIDEO_POSTER,
    )
    keyframe_metas = artifact_store.list(
        source_artifact_id=artifact_id,
        kind=ArtifactKind.DERIVED_VIDEO_KEYFRAME,
        limit=max(1, max_keyframes) + 1,
    )

    def _timestamp(meta: Any) -> int:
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

    frames: List[Any] = []
    if poster_meta is not None:
        frames.append(poster_meta)
    ordered_keyframes = sorted(keyframe_metas, key=_timestamp)
    for keyframe in ordered_keyframes[:max_keyframes]:
        if keyframe.id not in {getattr(item, "id", None) for item in frames}:
            frames.append(keyframe)

    for frame_meta in frames:
        frame_id = str(getattr(frame_meta, "id", "") or "")
        if not frame_id or frame_id in injected_image_artifact_ids:
            continue
        content_parts.append(
            MediaPart(
                media_type="image",
                mime_type=getattr(frame_meta, "content_type", None) or "image/jpeg",
                artifact_id=frame_id,
                detail="auto",
            )
        )
        injected_image_artifact_ids.add(frame_id)

    if frames:
        logger.info(
            "prepare_context_injected_video_keyframes",
            artifact_id=artifact_id,
            frame_count=len(frames),
            reason="no_transcript_available",
        )

def resolve_image_artifact(
    *,
    artifact_id: str,
    content_type: str,
    message_content: str,
    cache: Dict[str, Optional[Any]],
    artifact_store: Any,
    motet: Any,
    logger: Any,
) -> tuple[str, str]:
    derivation_name = select_image_derivation(
        message=message_content,
        task_hints=None,
        default="base",
    )
    derivation_kind = get_derivation_kind(derivation_name)

    derived_artifact_id = artifact_id
    image_part_content_type = content_type
    if derivation_kind:
        cache_key = f"{artifact_id}:{derivation_name}"
        if cache_key not in cache:
            derived_meta = artifact_store.find_derived(
                source_artifact_id=artifact_id,
                kind=derivation_kind,
            )
            cache[cache_key] = derived_meta
        cached_derived_meta = cache[cache_key]
        if cached_derived_meta:
            derived_artifact_id = cached_derived_meta.id
            image_part_content_type = getattr(cached_derived_meta, "content_type", None) or image_part_content_type
            logger.info(
                "using_derived_image",
                **motet.log_fields(
                    source_artifact_id=artifact_id,
                    derivation_name=derivation_name,
                    derived_artifact_id=derived_artifact_id,
                ),
            )
        else:
            logger.info(
                "derived_image_not_found_using_original",
                **motet.log_fields(
                    source_artifact_id=artifact_id,
                    derivation_name=derivation_name,
                ),
            )

    return derived_artifact_id, image_part_content_type

def resolve_derived_text_id(
    *,
    att: Dict[str, Any],
    artifact_id: str,
    filename: str,
    content_type: str,
    cache: Dict[str, Optional[str]],
    artifact_store: Any,
    motet: Any,
    logger: Any,
) -> Optional[str]:
    if artifact_id in cache:
        return cache[artifact_id]

    logger.debug(
        "prepare_context_looking_up_derived_text",
        **motet.log_fields(
            artifact_id=artifact_id,
            filename=filename,
            content_type=content_type,
        ),
    )
    derived_meta = artifact_store.find_derived(
        source_artifact_id=artifact_id,
        kind=ArtifactKind.DERIVED_TEXT,
    )
    text_id = derived_meta.id if derived_meta else None
    cache[artifact_id] = text_id
    if text_id:
        logger.debug(
            "prepare_context_found_derived_text",
            artifact_id=artifact_id,
            derived_text_id=text_id,
        )
    else:
        logger.debug(
            "prepare_context_no_derived_text",
            artifact_id=artifact_id,
            filename=filename,
            content_type=content_type,
            reason="no_derived_text_artifact_found",
        )
    return text_id

def resolve_derived_video_transcript_id(
    *,
    att: Dict[str, Any],
    artifact_id: str,
    filename: str,
    content_type: str,
    cache: Dict[str, Optional[str]],
    artifact_store: Any,
    motet: Any,
    logger: Any,
) -> Optional[str]:
    if artifact_id in cache:
        return cache[artifact_id]

    logger.debug(
        "prepare_context_looking_up_derived_video_transcript",
        **motet.log_fields(
            artifact_id=artifact_id,
            filename=filename,
            content_type=content_type,
        ),
    )
    derived_meta = artifact_store.find_derived(
        source_artifact_id=artifact_id,
        kind=ArtifactKind.DERIVED_VIDEO_TRANSCRIPT,
    )
    transcript_id = derived_meta.id if derived_meta else None
    cache[artifact_id] = transcript_id
    if transcript_id:
        logger.debug(
            "prepare_context_found_derived_video_transcript",
            artifact_id=artifact_id,
            derived_transcript_id=transcript_id,
        )
    else:
        logger.debug(
            "prepare_context_no_derived_video_transcript",
            artifact_id=artifact_id,
            filename=filename,
            content_type=content_type,
            reason="no_derived_video_transcript_artifact_found",
        )
    return transcript_id

def has_existing_attachment_text(
    content_parts: List[Any],
    *,
    text_id: str,
    filename: str,
) -> bool:
    for part in content_parts:
        text = getattr(part, "text", None)
        if not isinstance(text, str):
            continue
        if f"artifact_id='{text_id}'" in text or f"<attachment filename='{filename}'>" in text:
            return True
    return False

def inject_derived_text(
    *,
    content_parts: List[Any],
    artifact_id: str,
    text_id: str,
    content_type: str,
    filename: str,
    injected_text_artifact_ids: set[str],
    injected_text_hashes: set[str],
    artifact_store: Any,
    logger: Any,
    attachment_role: str = "extracted text artifact",
    max_chars: int = 50000,
    text_content: Optional[str] = None,
) -> None:
    try:
        if text_content is None:
            text_content = artifact_store.get(text_id)
        if not text_content:
            logger.warning(
                "prepare_context_derived_text_empty",
                artifact_id=artifact_id,
                derived_text_id=text_id,
            )
            return
        if isinstance(text_content, bytes):
            text_content = text_content.decode("utf-8", errors="ignore")

        original_length = len(text_content)
        if len(text_content) > max_chars:
            text_content = (
                text_content[:max_chars]
                + f"\n\n[Document truncated - showing first {max_chars} characters of {len(text_content)} total]"
            )
            logger.debug(
                "prepare_context_truncated_document",
                artifact_id=artifact_id,
                original_length=original_length,
                truncated_length=max_chars,
            )

        content_hash = hashlib.sha256(text_content.encode("utf-8", errors="ignore")).hexdigest()
        if content_hash in injected_text_hashes:
            logger.debug(
                "prepare_context_skipping_duplicate_text_hash",
                artifact_id=artifact_id,
                derived_text_id=text_id,
                filename=filename,
                reason="content_hash_already_in_context",
            )
            injected_text_artifact_ids.add(text_id)
            return

        content_parts.append(
            TextPart(
                text=(
                    f"<attachment artifact_id='{text_id}' source_artifact_id='{artifact_id}' "
                    f"source_content_type='{content_type}' content_hash='{content_hash}' "
                    f"filename='{filename}'>\n"
                    f"[Use source_artifact_id for tools that need the original binary file; "
                    f"artifact_id is the {attachment_role}.]\n"
                    f"{text_content}\n</attachment>"
                )
            )
        )
        injected_text_artifact_ids.add(text_id)
        injected_text_hashes.add(content_hash)
        logger.debug(
            "prepare_context_injected_document_text",
            artifact_id=artifact_id,
            filename=filename,
            content_hash=content_hash,
            text_length=len(text_content),
        )
    except Exception as e:
        logger.warning(
            "attachment_text_injection_failed",
            error=str(e),
            artifact_id=artifact_id,
            derived_text_id=text_id,
            exc_info=True,
        )

def _attr(value: Any) -> str:
    """A value safe inside a single-quoted ``<attachment>`` attribute."""
    return str(value or "").replace("&", "&amp;").replace("'", "&#39;").replace("<", "&lt;").replace(">", "&gt;")


def image_label_part(*, artifact_id: str, content_type: str, filename: str, shown: bool) -> TextPart:
    """The text part that names an attached image's artifact id, so the model can pass the
    original to a tool (edit it, describe it again). ``shown`` says whether the image's pixels
    follow on this message; an image from an earlier message is named, not shown again."""
    note = (
        "[The image follows. Pass this artifact_id to a tool that takes an image, e.g. to edit it.]"
        if shown else
        "[An image attached earlier, not shown again. Pass this artifact_id to a tool that takes an image.]"
    )
    return TextPart(
        text=(
            f"<attachment artifact_id='{_attr(artifact_id)}' source_content_type='{_attr(content_type)}' "
            f"filename='{_attr(filename)}' shown='{'image' if shown else 'label'}'>\n{note}\n</attachment>"
        )
    )


def inject_attachment_metadata(
    *,
    content_parts: List[Any],
    artifact_id: str,
    content_type: str,
    filename: str,
    bytes_value: Any,
    logger: Any,
    content_status: str = "pending_text_extraction",
    pending_message: str = (
        "The uploaded artifact is available by metadata, but extracted text/RAG chunks are not available yet. "
        "You can acknowledge the artifact exists, but do not claim to have read its contents until text or chunks are provided."
    ),
) -> None:
    """Expose source artifact metadata when derived text/RAG chunks are not ready."""

    if has_existing_attachment_text(content_parts, text_id=artifact_id, filename=filename):
        return

    content_parts.append(
        TextPart(
            text=(
                f"<attachment artifact_id='{_attr(artifact_id)}' source_artifact_id='{_attr(artifact_id)}' "
                f"source_content_type='{_attr(content_type)}' filename='{_attr(filename)}' "
                f"bytes='{_attr(bytes_value)}' content_status='{_attr(content_status)}'>\n"
                f"{pending_message}\n"
                "</attachment>"
            )
        )
    )
    logger.info(
        "prepare_context_injected_attachment_metadata",
        artifact_id=artifact_id,
        filename=filename,
        content_type=content_type,
        content_status=content_status,
        reason="derived_content_unavailable",
    )

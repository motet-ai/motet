"""
Motet - Attachment Content Provider

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The context pipeline stage that turns the files a person attached into
    message content. It makes no retrieval decision: each attachment stays on the message it was sent
    with. A document's derived text goes in whole when it fits the inline
    budget and the conversation's remaining budget, newest messages first;
    otherwise the message gets the document's outline (its size, its
    contents by page or heading, its opening) and a line saying how to
    search it and read pages or sections. An image attached to the latest
    message is an image part after a label naming its artifact id; an
    image on an earlier message keeps only the label; a video brings its transcript as text, or,
    without one, its metadata and keyframes. A file whose text is not ready
    is described by its metadata.

Dependencies:
    - attachment_parts: image and video recognition, derived-text lookups, attachment text parts
    - text_pages (text preparation strategy): the derived text's pages, for the outline
    - motet.core.tools.name_hints.model_tool_name: the tool to call, as the model's tool list shows it
    - context.types: ContextPipelineState

Usage:
    state = AttachmentContentProvider().apply(state, data=data, motet=motet, logger=logger)

Notes:
    - Budgets: ``artifact_rag_inline_tokens`` per document (default 16,000)
      and ``artifact_rag_conversation_tokens`` for every attachment in the
      conversation (default 48,000), at ``CHARS_PER_TOKEN`` characters a
      token. An outline is always kept, past the conversation's budget too.
    - A file attached twice gets its content on the newest message only.
    - ``context_info``: ``attachments_whole`` and ``attachments_outlined``
      (artifact ids).
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Set

from ...types import MediaPart, TextPart
from .attachment_parts import (
    image_label_part,
    inject_attachment_metadata,
    inject_derived_text,
    inject_video_keyframes,
    is_image_attachment,
    is_video_attachment,
    resolve_derived_text_id,
    resolve_derived_video_transcript_id,
    resolve_image_artifact,
)
from .types import ContextPipelineState

#: Characters per token for the attachment budgets (a lightweight approximation, no tokenizer).
CHARS_PER_TOKEN = 4
#: Headings an outline names at most.
OUTLINE_MAX_ENTRIES = 60
#: How much of a document's opening an outline shows.
OUTLINE_OPENING_CHARS = 4000
_VIDEO_MAX_KEYFRAMES = 4
_HEADING_LINE = re.compile(r"^\s*(?:#{1,6}\s+(?P<md>\S.{0,90})|(?P<num>\d+(?:\.\d+)*[.)]?\s+[A-Za-z].{0,80}))\s*$")


def _heading(line: str) -> Optional[str]:
    match = _HEADING_LINE.match(line)
    if not match:
        return None
    return (match.group("md") or match.group("num") or "").strip() or None


def _evenly(entries: List[str], limit: int) -> List[str]:
    """At most ``limit`` entries spread over the whole list, first and last kept."""
    if len(entries) <= limit:
        return entries
    step = (len(entries) - 1) / (limit - 1)
    return [entries[round(i * step)] for i in range(limit)]


def document_outline(text: str) -> tuple[str, str]:
    """(the size line, the contents and opening) of a document too long to include whole."""
    from ...artifacts.preparation.strategies.text import text_pages

    pages = text_pages(text)
    entries: List[str] = []
    if pages:
        for number, page_text in pages:
            for line in page_text.splitlines()[1:]:
                heading = _heading(line)
                if heading:
                    entries.append(f"p.{number}: {heading}")
                    break
        size = f"{len(pages)} pages, {len(text):,} characters"
    else:
        for line in text.splitlines():
            heading = _heading(line)
            if heading and (not entries or entries[-1] != heading):
                entries.append(heading)
        size = f"{len(text):,} characters"
    shown = _evenly(entries, OUTLINE_MAX_ENTRIES)
    contents = "\n".join(shown)
    if len(shown) < len(entries):
        contents += f"\n({len(entries)} headings in all; read by page or section for the others)"
    body = (f"Contents:\n{contents}\n\n" if contents else "") + f"Opening:\n{text[:OUTLINE_OPENING_CHARS]}"
    return size, body


def _outline_part(*, source_id: str, text_id: str, content_type: str, filename: str, text: str) -> TextPart:
    from ...tools.name_hints import model_tool_name

    size, body = document_outline(text)
    tool_call = model_tool_name("core.tool_call")
    how = (
        f"[{filename} is {size}: too long to include whole, so this is its outline and opening. For the rest, "
        f"call {tool_call} with tool_name \"core.search_artifacts\" and parameters {{\"query\": your question, "
        f"\"artifact_ids\": [\"{source_id}\"]}}, or with tool_name \"core.artifact_read\" and parameters "
        f"{{\"artifact_id\": \"{source_id}\", \"page\": a page}} or {{\"artifact_id\": \"{source_id}\", "
        f"\"section\": a section}}.]"
    )
    return TextPart(text=(
        f"<attachment artifact_id='{text_id}' source_artifact_id='{source_id}' source_content_type='{content_type}' "
        f"filename='{filename}' shown='outline'>\n{how}\n{body}\n</attachment>"
    ))


class AttachmentContentProvider:
    """Each attachment on its own message: whole when it fits, else its outline."""

    name = "attachment_content"

    def apply(self, state: ContextPipelineState, *, data: Any, motet: Any, logger: Any) -> ContextPipelineState:
        if not state.messages:
            return state
        from ...artifacts import get_artifact_store

        t0 = time.perf_counter()
        cfg = getattr(getattr(motet, "stack", None), "config", None)
        inline_chars = int(getattr(cfg, "artifact_rag_inline_tokens", 16000)) * CHARS_PER_TOKEN
        remaining_chars = int(getattr(cfg, "artifact_rag_conversation_tokens", 48000)) * CHARS_PER_TOKEN
        store = getattr(motet, "artifact_store", None) or get_artifact_store()
        last = state.messages[-1]
        seen: Set[str] = set()
        caches: Dict[str, Dict[str, Any]] = {"text": {}, "transcript": {}, "image": {}}
        whole: List[str] = []
        outlined: List[str] = []
        images: Set[str] = set()

        for msg in reversed(state.messages):
            attachments = [a for a in (getattr(msg, "attachments", None) or [])
                           if isinstance(a, dict) and a.get("artifact_id")]
            if not attachments:
                continue
            current = msg is last
            parts = list(getattr(msg, "content_parts", None) or [TextPart(text=msg.content)])
            added = len(parts)
            for att in attachments:
                source_id = str(att["artifact_id"])
                if source_id in seen:
                    continue
                seen.add(source_id)
                filename = str(att.get("filename") or "")
                content_type = str(att.get("content_type") or "")
                is_image, content_type = is_image_attachment(content_type, filename, artifact_id=source_id,
                                                             logger=logger)
                if is_image:
                    parts.append(image_label_part(artifact_id=source_id, content_type=content_type,
                                                  filename=filename, shown=current))
                    if current:
                        image_id, mime = resolve_image_artifact(
                            artifact_id=source_id, content_type=content_type, message_content=msg.content or "",
                            cache=caches["image"], artifact_store=store, motet=motet, logger=logger)
                        parts.append(MediaPart(media_type="image", mime_type=mime, artifact_id=image_id, detail="auto"))
                        images.add(image_id)
                    continue
                is_video, content_type = is_video_attachment(content_type, filename, artifact_id=source_id,
                                                             logger=logger)
                if is_video:
                    text_id = resolve_derived_video_transcript_id(
                        att=att, artifact_id=source_id, filename=filename, content_type=content_type,
                        cache=caches["transcript"], artifact_store=store, motet=motet, logger=logger)
                    if not text_id:
                        if current:
                            inject_attachment_metadata(
                                content_parts=parts, artifact_id=source_id, content_type=content_type,
                                filename=filename, bytes_value=att.get("bytes"), logger=logger,
                                content_status="pending_video_transcript",
                                pending_message=("The uploaded video has no transcript yet. Do not claim to know "
                                                 "what is said in it."))
                            inject_video_keyframes(content_parts=parts, artifact_id=source_id, artifact_store=store,
                                                   injected_image_artifact_ids=images,
                                                   max_keyframes=_VIDEO_MAX_KEYFRAMES, logger=logger)
                        continue
                    role = "video transcript"
                else:
                    text_id = resolve_derived_text_id(
                        att=att, artifact_id=source_id, filename=filename, content_type=content_type,
                        cache=caches["text"], artifact_store=store, motet=motet, logger=logger)
                    if not text_id:
                        inject_attachment_metadata(content_parts=parts, artifact_id=source_id,
                                                   content_type=content_type, filename=filename,
                                                   bytes_value=att.get("bytes"), logger=logger)
                        continue
                    role = "extracted text artifact"
                raw = store.get(text_id)
                text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw or "")
                if not text:
                    continue
                if len(text) <= inline_chars and len(text) <= remaining_chars:
                    inject_derived_text(content_parts=parts, artifact_id=source_id, text_id=text_id,
                                        content_type=content_type, filename=filename,
                                        injected_text_artifact_ids=set(), injected_text_hashes=set(),
                                        artifact_store=store, logger=logger, attachment_role=role,
                                        max_chars=len(text) + 1, text_content=text)
                    remaining_chars -= len(text)
                    whole.append(source_id)
                else:
                    part = _outline_part(source_id=source_id, text_id=text_id, content_type=content_type,
                                         filename=filename or source_id, text=text)
                    parts.append(part)
                    remaining_chars -= len(part.text)
                    outlined.append(source_id)
            if len(parts) > added:
                msg.content_parts = parts  # type: ignore[attr-defined]

        state.context_info["attachments_whole"] = whole
        state.context_info["attachments_outlined"] = outlined
        state.timings["attachment_content_s"] = round(time.perf_counter() - t0, 3)
        return state

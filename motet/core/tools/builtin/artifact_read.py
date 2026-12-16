"""
Motet - Artifact Read Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Agent-facing tool that returns derived text for an artifact by ID: one
    of the person's own files, or another person's file shared with the
    project (``project_file`` on the result). Resolves DERIVED_TEXT and DERIVED_VIDEO_TRANSCRIPT from source
    artifacts and reads it whole, by page, by section, or in character
    windows for long texts. A stored tool result is read as the loop showed
    it (``extract_text_from_mcp_result`` over its JSON), so the offset an
    observation's cut marker names is the place to read on from. A
    text-readable source without derived text is read as stored.

Dependencies:
    - pydantic for tool parameter schema validation
    - ToolRegistry for built-in tool registration
    - motet.artifact_store for the person's own files; project_files.readable_source for a shared file
    - text_pages (text preparation strategy) to cut the text at its page separators
    - ArtifactChunkRepository for a section's chunks (heading paths from preparation)

Usage:
    Tool call: core.artifact_read({"artifact_id": "source-1"})
    Tool call: core.artifact_read({"artifact_id": "source-1", "page": 81, "page_count": 2})
    Tool call: core.artifact_read({"artifact_id": "source-1", "section": "Termination"})

Notes:
    - A stored tool result (a tool_artifact whose metadata says
      ``stored_as: tool_result``) is always read from its own payload, never
      from a derived text: the derivation renders JSON differently and its
      offsets would not match the cut marker's. Any other tool_artifact (a
      file a tool wrote, an output saved when it was cleared) is read as the
      file it is. Other sources prefer derived text and fall back to a
      text-readable payload when there is none.
    - A windowed read (motet.core.tools.windowing): one window is at most one
      head-clip budget (48k by default), which is also the default of
      max_chars. ``text`` is what the loop shows the model: the window, plus
      a footer naming the next offset_chars when the artifact goes on. The
      window is delivered whole and never stored as a new tool_artifact, so
      no artifact_read pointer is ever appended to an artifact_read result.
    - Returns a structured not-ready result when derivation is still async for
      non-text sources (PDF, video, images).
    - ``text`` is the only part the model sees; a page, section or project
      file read names the file (and "project file") on its first line.
    - ``page`` reads whole pages, cut at the ``--- Page N (...) ---`` lines
      text extraction writes (PDF pages, slides). ``section`` reads, in
      order, the indexed chunks whose heading path contains it, the overlap
      between neighbours removed; with no match the result lists the file's
      sections. Both are the person's own files (scope ``principal``) and
      still go through the character window.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from ...artifacts import ArtifactKind
from ...artifacts.kind_labels import is_text_content_type
from ..registry import ToolRegistry
from ..result_formatting import extract_text_from_mcp_result
from ..windowing import WINDOW_MAX_CHARS, char_window, paged_observation, windowed_presentation
from motet.core.commands.context import get_motet_context_optional

#: Pages one call can read.
MAX_PAGES_PER_READ = 10
#: Sections listed when a section name matches none.
MAX_SECTIONS_LISTED = 40
#: Longest overlap looked for between neighbouring chunks of a section (the text strategy overlaps 300).
_MAX_CHUNK_OVERLAP = 600

#: A call without max_chars gets one full window.
_DEFAULT_MAX_CHARS = WINDOW_MAX_CHARS



class ArtifactReadParams(BaseModel):
    """Parameters for reading derived artifact text."""

    artifact_id: str = Field(..., description="Source or derived artifact ID to read")
    offset_chars: int = Field(
        default=0,
        ge=0,
        description=(
            "Character offset into the text for windowed reads. The result "
            "reports total_chars and truncated; the next window starts at "
            "offset_chars + returned_chars."
        ),
    )
    page: Optional[int] = Field(
        default=None,
        ge=1,
        description="Read from this page (PDF page or slide number, as search passages give it)",
    )
    page_count: int = Field(
        default=1,
        ge=1,
        le=MAX_PAGES_PER_READ,
        description=f"How many pages to read from page: 1 to {MAX_PAGES_PER_READ}",
    )
    section: Optional[str] = Field(
        default=None,
        description="Read the section whose heading contains this text, as search passages name it",
    )
    max_chars: Optional[int] = Field(
        default=None,
        ge=1,
        le=WINDOW_MAX_CHARS,
        description=(
            f"Maximum characters to return in this window: 1 to {WINDOW_MAX_CHARS}, "
            f"default {_DEFAULT_MAX_CHARS}. The window is delivered whole; page "
            "with offset_chars for longer texts."
        ),
    )


def _resolve_derived_text_id(artifact_store: Any, artifact_id: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve (source_artifact_id, derived_text_id) for a source or derived ID."""

    meta = artifact_store.get_metadata(artifact_id)
    if meta is None:
        return None, None

    kind = str(getattr(meta, "kind", "") or "")
    if kind in {
        ArtifactKind.DERIVED_TEXT.value,
        ArtifactKind.DERIVED_VIDEO_TRANSCRIPT.value,
    }:
        source_id = str(getattr(meta, "source_artifact_id", None) or artifact_id)
        return source_id, artifact_id

    source_id = artifact_id
    for derived_kind in (ArtifactKind.DERIVED_TEXT, ArtifactKind.DERIVED_VIDEO_TRANSCRIPT):
        derived_meta = artifact_store.find_derived(source_artifact_id=source_id, kind=derived_kind)
        if derived_meta is not None:
            return source_id, derived_meta.id
    return source_id, None


def _is_text_readable_source(meta: Any) -> bool:
    """True when the source payload itself can be returned as text without derivation."""
    if meta is None:
        return False
    if _is_tool_result(meta):
        return True
    return is_text_content_type(str(getattr(meta, "content_type", "") or ""))


def _payload_to_text(payload: Any) -> str:
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="ignore")
    return str(payload)


def _is_tool_result(meta: Any) -> bool:
    """Whether the artifact is a call's whole result as ``core.tool_execution`` stored it.

    Other tool artifacts (a file a tool wrote, an output cleared from a
    turn's prompt) are files and are read as files.
    """
    if str(getattr(meta, "kind", "") or "") != ArtifactKind.TOOL_ARTIFACT.value:
        return False
    bag = getattr(meta, "metadata", None)
    return isinstance(bag, dict) and bag.get("stored_as") == "tool_result"


def _tool_result_text(payload: Any) -> str:
    """A stored tool result as the loop rendered it for the model; a payload that is not JSON as stored."""
    text = _payload_to_text(payload)
    try:
        value = json.loads(text)
    except ValueError:
        return text
    return extract_text_from_mcp_result(value) if isinstance(value, (dict, list)) else text


def _join_overlapping(parts: list[str]) -> str:
    """Neighbouring chunk texts joined with the text they share (the chunker's overlap) said once."""

    joined = ""
    for part in parts:
        if not joined:
            joined = part
            continue
        overlap = 0
        for size in range(min(len(joined), len(part), _MAX_CHUNK_OVERLAP), 0, -1):
            if joined.endswith(part[:size]):
                overlap = size
                break
        joined += part[overlap:] if overlap else "\n\n" + part
    return joined


def _page_selection(text: str, first: int, count: int) -> tuple[Optional[str], str]:
    """(the pages' text, a label) or (None, why not)."""

    from ...artifacts.preparation.strategies.text import text_pages

    pages = text_pages(text)
    if not pages:
        return None, "This file has no pages. Read it by section or with offset_chars."
    last = pages[-1][0]
    chosen = [page_text for number, page_text in pages if first <= number < first + count]
    if not chosen:
        return None, f"Page {first} is not in this file: it has pages {pages[0][0]} to {last}."
    end = min(first + count - 1, last)
    span = f"page {first}" if end == first else f"pages {first}-{end}"
    return "\n\n".join(chosen), f"{span} of {last}"


def _section_selection(motet: Any, source_artifact_id: str, section: str) -> tuple[Optional[str], str]:
    """(the section's text, a label) or (None, why not, with the file's sections)."""

    from ...rag import ArtifactChunkRepository, ArtifactRetrievalScope

    chunks = ArtifactChunkRepository().list_scoped_chunks(
        tenant_id=str(getattr(motet, "tenant_id", "") or ""), project_id=str(getattr(motet, "project_id", "") or ""),
        principal_id=getattr(motet, "principal_id", None), role="user",
        conversation_id=getattr(motet, "conversation_id", None), scope=ArtifactRetrievalScope.PRINCIPAL,
        artifact_ids=[source_artifact_id], max_candidates=5000,
    )
    chunks.sort(key=lambda chunk: chunk.chunk_index)
    want = section.strip().lower()

    def _path(chunk: Any) -> list[str]:
        return [str(part) for part in (getattr(chunk.coordinates, "heading_path", None) or []) if str(part).strip()]

    matched = [chunk for chunk in chunks if any(want in part.lower() for part in _path(chunk))]
    if not matched:
        listed: list[str] = []
        for chunk in chunks:
            label = " > ".join(_path(chunk))
            if label and label not in listed:
                listed.append(label)
        if not listed:
            return None, "This file has no indexed sections. Read it by page or with offset_chars."
        more = "" if len(listed) <= MAX_SECTIONS_LISTED else f" (and {len(listed) - MAX_SECTIONS_LISTED} more)"
        return None, (f"No section of this file is headed '{section}'. Its sections: "
                      + "; ".join(listed[:MAX_SECTIONS_LISTED]) + more + ".")
    blocks: list[str] = []
    current: Optional[str] = None
    segment: list[str] = []
    for chunk in matched:
        label = " > ".join(_path(chunk))
        if label != current and segment:
            blocks.append(f"[{current}]\n{_join_overlapping(segment)}")
            segment = []
        current = label
        segment.append(chunk.content_text or "")
    blocks.append(f"[{current}]\n{_join_overlapping(segment)}")
    return "\n\n".join(blocks), f"section {section}"


def _windowed_ok_result(
    *,
    parsed: ArtifactReadParams,
    source_artifact_id: str,
    text: str,
    content_type: str,
    filename: str,
    derived_artifact_id: Optional[str],
    raw_fallback: bool,
    project_file: bool,
    selection: str = "",
) -> Dict[str, Any]:
    window = char_window(
        text,
        offset_chars=parsed.offset_chars,
        max_chars=parsed.max_chars,
        default_max_chars=_DEFAULT_MAX_CHARS,
    )
    label = ", ".join(part for part in (filename, "project file" if project_file else "", selection) if part)
    result: Dict[str, Any] = {
        "status": "ok",
        "artifact_id": parsed.artifact_id,
        "source_artifact_id": source_artifact_id,
        "derived_artifact_id": derived_artifact_id,
        "filename": filename,
        "content_type": content_type,
        **window,
        # What the loop shows the model: the window and, when it goes on, the next offset.
        "text": (f"[{label}]\n" if selection or project_file else "") + paged_observation("artifact_read", window),
    }
    if project_file:
        result["project_file"] = True
    if selection:
        result["selection"] = selection
        # Where the read is, for the turn's citations (motet.core.tools.citations).
        if parsed.page is not None:
            result["page"] = parsed.page
        elif parsed.section and parsed.section.strip():
            result["section"] = parsed.section.strip()
    if raw_fallback:
        result["read_source"] = "raw_payload"
    return result


def _selected(parsed: ArtifactReadParams, motet: Any, source_artifact_id: str,
              text: str) -> tuple[Optional[str], str]:
    """The text a page or section read asks for, and its label; the whole text otherwise."""

    if parsed.page is not None:
        return _page_selection(text, parsed.page, parsed.page_count)
    if parsed.section and parsed.section.strip():
        return _section_selection(motet, source_artifact_id, parsed.section)
    return text, ""


def _not_in_file(parsed: ArtifactReadParams, source_artifact_id: str, message: str) -> Dict[str, Any]:
    return {"status": "not_found", "artifact_id": parsed.artifact_id, "source_artifact_id": source_artifact_id,
            "message": message}


def project_file_store(motet: Any, artifact_id: str) -> Any:
    """A project-bound store for another person's file shared with the project; None for any other file."""
    from motet.core.artifacts import get_artifact_store
    from motet.core.artifacts.project_files import project_store, readable_source

    tenant_id, project_id = str(getattr(motet, "tenant_id", "") or ""), str(getattr(motet, "project_id", "") or "")
    principal_id = str(getattr(motet, "principal_id", "") or "")
    if not (tenant_id and project_id and principal_id):
        return None
    raw = get_artifact_store()
    found = readable_source(raw, artifact_id, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
    if found is None or not found[1]:
        return None
    return project_store(raw, tenant_id=tenant_id, project_id=project_id)


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Read derived text for an artifact with optional windowing (the person's own file, or a project file)."""
    parsed = ArtifactReadParams(**(params or {}))
    motet = get_motet_context_optional()
    if motet is None:
        return {
            "status": "error",
            "error": "Motet context is required to read artifacts",
        }

    artifact_store = getattr(motet, "artifact_store", None)
    if artifact_store is None:
        return {
            "status": "error",
            "error": "Artifact store is unavailable",
        }

    source_artifact_id, derived_artifact_id = _resolve_derived_text_id(artifact_store, parsed.artifact_id)
    project_file = False
    if not source_artifact_id:
        shared_store = project_file_store(motet, parsed.artifact_id)
        if shared_store is not None:
            artifact_store, project_file = shared_store, True
            source_artifact_id, derived_artifact_id = _resolve_derived_text_id(artifact_store, parsed.artifact_id)
    if not source_artifact_id:
        return {
            "status": "not_found",
            "artifact_id": parsed.artifact_id,
            "message": f"Artifact '{parsed.artifact_id}' was not found in the current tenant scope.",
        }

    source_meta = artifact_store.get_metadata(source_artifact_id)
    if _is_tool_result(source_meta):
        derived_artifact_id = None
    if not derived_artifact_id:
        # A stored tool result, or a text source with no derived text: read the payload itself.
        if _is_text_readable_source(source_meta):
            payload = artifact_store.get(source_artifact_id)
            if payload not in (None, "", b""):
                content_type = str(
                    getattr(source_meta, "content_type", None) or "application/octet-stream"
                )
                filename = str(
                    (getattr(source_meta, "metadata", None) or {}).get("filename")
                    or source_artifact_id
                )
                text = _tool_result_text(payload) if _is_tool_result(source_meta) else _payload_to_text(payload)
                selected, selection = _selected(parsed, motet, source_artifact_id, text)
                if selected is None:
                    return _not_in_file(parsed, source_artifact_id, selection)
                return _windowed_ok_result(
                    parsed=parsed,
                    source_artifact_id=source_artifact_id,
                    text=selected,
                    selection=selection,
                    content_type=content_type,
                    filename=filename,
                    derived_artifact_id=None,
                    raw_fallback=True,
                    project_file=project_file,
                )
        return {
            "status": "not_ready",
            "artifact_id": parsed.artifact_id,
            "source_artifact_id": source_artifact_id,
            "message": (
                "Derived text is not available yet for this artifact. "
                "Derivation may still be running; try again shortly."
            ),
        }

    payload = artifact_store.get(derived_artifact_id)
    if payload in (None, "", b""):
        return {
            "status": "not_ready",
            "artifact_id": parsed.artifact_id,
            "source_artifact_id": source_artifact_id,
            "derived_artifact_id": derived_artifact_id,
            "message": "Derived text exists but is empty or not yet materialized.",
        }

    derived_meta = artifact_store.get_metadata(derived_artifact_id)
    content_type = str(getattr(source_meta, "content_type", None) or "application/octet-stream")
    filename = str(
        (getattr(source_meta, "metadata", None) or {}).get("filename")
        or (getattr(derived_meta, "metadata", None) or {}).get("filename")
        or source_artifact_id
    )
    selected, selection = _selected(parsed, motet, source_artifact_id, _payload_to_text(payload))
    if selected is None:
        return _not_in_file(parsed, source_artifact_id, selection)
    return _windowed_ok_result(
        parsed=parsed,
        source_artifact_id=source_artifact_id,
        text=selected,
        selection=selection,
        content_type=content_type,
        filename=filename,
        derived_artifact_id=derived_artifact_id,
        raw_fallback=False,
        project_file=project_file,
    )


def _format_observation(result: Dict[str, Any]) -> str:
    status = result.get("status", "unknown")
    text = str(result.get("text") or "").strip()
    if status == "ok" and text:
        return text
    returned = int(result.get("returned_chars") or 0)
    total = int(result.get("total_chars") or 0)
    message = str(result.get("message") or result.get("error") or "").strip()
    line = f"artifact_read(status={status}, returned_chars={returned}, total_chars={total})"
    if message:
        line = f"{line} {message}"
    return line


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.artifact_read",
        description=(
            "Read a file's text by artifact_id: a page or a few pages (page, page_count), a section "
            "by its heading (section), or the whole text. Use after core.search_artifacts to read "
            "around a passage (its page or section), or when an attachment or a clipped tool result "
            "points here. Do not use it to find where something is in a file; call core.search_artifacts "
            "instead. Pass the artifact_id from a "
            "search passage or attachment metadata. Returns one window of up to max_chars "
            f"({WINDOW_MAX_CHARS}, the default); page longer texts with offset_chars using total_chars "
            "from the result. An unknown page or section returns the file's pages or sections."
        ),
        func=run,
        tool_schema=ArtifactReadParams,
        category="artifacts",
        observation_formatter=_format_observation,
        presentation={**windowed_presentation(), "activity": "Reading a file"},
        default_timeout_seconds=20.0,
        suggested_max_calls=3,
        cost_class="low",
        keywords=[
            "artifact",
            "attachment",
            "read artifact",
            "full text",
            "transcript",
            "document",
            "artifact_id",
            "source_artifact_id",
            "page",
            "section",
        ],
    )


__all__ = ["ArtifactReadParams", "register", "run"]

"""
Motet - Artifact List Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Agent-facing tool that lists the files the person has uploaded in this
    project and the files shared with the project (uploads, or files from
    someone's chats), newest first, filtered
    by name, kind, upload date or the current conversation. Each file comes
    with its artifact id, kind, pages, upload date, whether it is from this
    conversation, whether search can find it yet, and ``project_file`` (with
    ``owner``, the name its owner shared it under, when known) for another
    person's shared file. Metadata only: it never returns a file's
    content (search with core.search_artifacts, read with
    core.artifact_read).

Dependencies:
    - project_files.usable_files: the person's uploads and the project's shared files, with their index entries
    - motet.core.artifacts.kind_labels: the file's kind as a person says it

Usage:
    Tool call: core.artifact_list({"name": "agreement"})
    Tool call: core.artifact_list({"kind": "PDF", "since": "2026-10-01"})

Notes:
    - Files come from ``usable_files``: the chunk index (every indexed file
      the person can use) and the newest ``RECENT_UPLOADS`` uploads in the
      store; names are sealed, so each listed file's metadata is opened.
    - An index that cannot be read is logged and reported
      (``index_unavailable``); the store's uploads are still listed.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from ...artifacts.kind_labels import file_kind
from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


#: Uploads read from the store besides the indexed files (catches files not indexed yet).
RECENT_UPLOADS = 100

FileKind = Literal["PDF", "Word document", "spreadsheet", "slides", "text", "JSON", "image", "video", "audio"]


class ArtifactListParams(BaseModel):
    """Filters for listing the person's files."""

    name: Optional[str] = Field(default=None, description="Only files whose name contains this text (any case)")
    kind: Optional[FileKind] = Field(default=None, description="Only files of this kind")
    since: Optional[str] = Field(default=None, description="Only files uploaded on or after this date (YYYY-MM-DD)")
    this_conversation: bool = Field(default=False, description="Only files uploaded in this conversation")
    limit: int = Field(default=20, ge=1, le=50, description="Most files to return, newest first: 1 to 50")


def _since(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    return datetime.strptime(value.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """List the person's files in the project, newest first, with the filters applied."""

    parsed = ArtifactListParams(**(params or {}))
    motet = get_motet_context_optional()
    if motet is None:
        return {"status": "error", "error": "Motet context is required to list files"}
    try:
        since = _since(parsed.since)
    except ValueError:
        return {"status": "error", "error": f"since must be a date as YYYY-MM-DD, not {parsed.since!r}"}

    from ...artifacts import get_artifact_store
    from ...artifacts.project_files import usable_files

    usable, index_unavailable = usable_files(get_artifact_store(), tenant_id=str(motet.tenant_id),
                                             project_id=str(motet.project_id), principal_id=str(motet.principal_id),
                                             limit=RECENT_UPLOADS)
    conversation_id = str(getattr(motet, "conversation_id", "") or "")
    wanted_name = (parsed.name or "").strip().lower()
    rows: List[Dict[str, Any]] = []
    for f in usable:
        meta, artifact_id = f.meta, f.meta.id
        bag = getattr(meta, "metadata", None) or {}
        name = str(bag.get("filename") or artifact_id)
        kind = file_kind(str(getattr(meta, "content_type", "") or ""))
        created = float(getattr(meta, "created_at", 0.0) or 0.0)
        here = bool(conversation_id) and str(bag.get("conversation_id") or "") == conversation_id
        if wanted_name and wanted_name not in name.lower():
            continue
        if parsed.kind and kind != parsed.kind:
            continue
        if since is not None and created < since:
            continue
        if parsed.this_conversation and not here:
            continue
        entry: Dict[str, Any] = {"file": name, "artifact_id": artifact_id, "kind": kind,
                                 "uploaded": datetime.fromtimestamp(created, tz=timezone.utc).strftime("%Y-%m-%d"),
                                 "searchable": f.indexed is not None}
        pages = getattr(f.indexed, "pages", 0)
        if pages:
            entry["pages"] = pages
        if here:
            entry["this_conversation"] = True
        if f.project_file:
            entry["project_file"] = True
            if f.share and f.share.get("name"):
                entry["owner"] = str(f.share["name"])  # only a file's owner shares it
        if f.from_chat:
            entry["from_chat"] = True
        rows.append(entry)
    shown = rows[: parsed.limit]
    result: Dict[str, Any] = {"status": "ok", "files": shown, "count": len(rows), "shown": len(shown)}
    if index_unavailable:
        result["index_unavailable"] = True
    return result


def _format_observation(result: Dict[str, Any]) -> str:
    return f"artifact_list(status={result.get('status')}, count={result.get('count', 0)}, shown={result.get('shown', 0)})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.artifact_list",
        description=(
            "List the files the person has uploaded in this project and the files shared with the project "
            "(project_file, with its owner's name when known: uploads, or images and files from someone's chats), "
            "newest first: by name, kind (PDF, Word "
            "document, spreadsheet, slides, text, image, video, audio), upload date or this conversation. Use "
            "it to find a file the person names or to see what they have. Returns each file's name, "
            "artifact_id, kind, pages, upload date and whether search can find it yet; a file from_chat that "
            "search cannot find (an image) is opened with core.artifact_view or core.artifact_read. It returns no "
            "content: to answer from files, call core.search_artifacts instead, and to read one, "
            "core.artifact_read with its artifact_id."
        ),
        func=run,
        tool_schema=ArtifactListParams,
        category="artifacts",
        observation_formatter=_format_observation,
        default_timeout_seconds=20.0,
        suggested_max_calls=2,
        cost_class="low",
        keywords=["files", "list files", "uploads", "documents", "my files", "artifact", "attachments"],
        presentation={"activity": "Listing your files"},
    )


__all__ = ["ArtifactListParams", "register", "run"]

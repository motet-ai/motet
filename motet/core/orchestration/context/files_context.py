"""
Motet - Files Context Provider

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    The context pipeline stage that tells the model the person has files
    and how to answer from them. A turn whose person has indexed files in
    the project, or whose project has shared files, gets two system
    messages before their latest message: the Files section (search with
    core.search_artifacts, read a page or section with core.artifact_read,
    cite file and page) and the file list (at most ``FILES_LISTED``, this
    conversation's files first, then newest, each with its type, pages,
    date, artifact id and "project file" for another person's shared file).
    A person with neither gets no message. The
    stage makes no retrieval decision: the model searches.

Dependencies:
    - ArtifactChunkRepository.indexed_files: the person's indexed files, one FT.AGGREGATE
    - project_files.project_metadata: the names of the files shown (names are sealed, not in the index)
    - context.types: ContextPipelineState

Usage:
    state = FilesContextProvider().apply(state, data=data, motet=motet, logger=logger)

Notes:
    - The Files section is Motet's authored text (``AUTHORED_PROMPT_KEY``, so
      model.py writes its tool names in wire form); the list is data and
      carries no such key. Both are ``cache_volatile``: an upload changes the
      list, and the section appears with the first file.
    - ``context_info``: ``files_total`` (the person's indexed files),
      ``files_listed`` (shown), ``files_error`` when the index could not be read.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, List

from ...artifacts.kind_labels import file_kind
from .types import ContextPipelineState

#: Files named in a turn's list.
FILES_LISTED = 10

FILES_SECTION = (
    "Files: the person's indexed files in this project, and the files shared with the project, are listed in "
    "the next message; files from earlier conversations count too. When a question may be answered by them, search before you "
    "answer: call core.tool_call with tool_name \"core.search_artifacts\" and parameters {\"query\": the "
    "question in your words}. To read around a passage, call core.tool_call with tool_name "
    "\"core.artifact_read\" and parameters {\"artifact_id\": its id, \"page\": its page} or "
    "{\"artifact_id\": its id, \"section\": its section}. To find files by name, type or date (the list "
    "shows only some), call core.tool_call with tool_name \"core.artifact_list\". Cite the file and page you "
    "used. Do not say a file does not mention something before searching it."
)

def _file_line(name: str, file: Any, *, here: bool, project_file: bool) -> str:
    details = [file_kind(file.content_type)]
    if file.pages:
        details.append(f"{file.pages} pages" if file.pages != 1 else "1 page")
    if file.created_at:
        details.append(datetime.fromtimestamp(file.created_at, tz=timezone.utc).strftime("%Y-%m-%d"))
    if here:
        details.append("this conversation")
    if project_file:
        details.append("project file")
    return f"- {name} ({', '.join(details)}) artifact_id {file.source_artifact_id}"


def _system_message(content: str, *, authored: bool) -> Any:
    from motet.core.types import AUTHORED_PROMPT_KEY, Message

    metadata = {"source": "files", "cache_volatile": True}
    if authored:
        metadata[AUTHORED_PROMPT_KEY] = True
    return Message(role="system", content=content, metadata=metadata)


class FilesContextProvider:
    """Lists the person's indexed files and says how to search and read them."""

    name = "files"

    def apply(self, state: ContextPipelineState, *, data: Any, motet: Any, logger: Any) -> ContextPipelineState:
        cfg = getattr(getattr(motet, "stack", None), "config", None)
        if not bool(getattr(cfg, "artifact_rag_enabled", True)):
            return state
        principal_id = str(getattr(motet, "principal_id", "") or "")
        tenant_id = str(getattr(motet, "tenant_id", "") or "")
        project_id = str(getattr(motet, "project_id", "") or "")
        if not (principal_id and tenant_id and project_id):
            return state

        from motet.core.rag import ArtifactChunkRepository

        t0 = time.perf_counter()
        try:
            files = ArtifactChunkRepository().indexed_files(
                tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
            )
        except Exception as e:
            # The turn runs without the list; the failure is logged and recorded, not read as "no files".
            logger.error("files_context_list_failed", tenant_id=tenant_id,
                         conversation_id=getattr(motet, "conversation_id", None),
                         error=str(e), error_type=type(e).__name__, exc_info=True)
            state.context_info["files_error"] = str(e)
            return state
        state.context_info["files_total"] = len(files)
        if not files:
            state.context_info["files_listed"] = 0
            return state

        conversation_id = str(getattr(motet, "conversation_id", "") or "")
        ordered = [f for f in files if conversation_id and f.conversation_id == conversation_id]
        ordered += [f for f in files if not (conversation_id and f.conversation_id == conversation_id)]
        shown = ordered[:FILES_LISTED]
        from motet.core.artifacts import get_artifact_store
        from motet.core.artifacts.project_files import project_metadata

        store = get_artifact_store()
        lines: List[str] = []
        for file in shown:
            project_file = file.shared and file.principal_id != principal_id
            meta = project_metadata(store, file.source_artifact_id, tenant_id=tenant_id, project_id=project_id)
            name = str(((getattr(meta, "metadata", None) or {}).get("filename")) or file.source_artifact_id)
            lines.append(_file_line(name, file, here=bool(conversation_id) and file.conversation_id == conversation_id,
                                    project_file=project_file))
        more = len(files) - len(shown)
        header = f"The person's files and the project's shared files ({len(files)}):"
        listing = "\n".join([header, *lines] + ([f"…and {more} more."] if more > 0 else []))

        messages = list(state.messages)
        at = len(messages) - 1 if messages and getattr(messages[-1], "role", None) == "user" else len(messages)
        messages[at:at] = [_system_message(FILES_SECTION, authored=True), _system_message(listing, authored=False)]
        state.messages = messages
        state.context_info["files_listed"] = len(shown)
        state.timings["files_s"] = round(time.perf_counter() - t0, 3)
        return state

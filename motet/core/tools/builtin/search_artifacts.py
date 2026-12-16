"""
Motet - Artifact Search Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    The agent's search over the person's indexed files (artifact RAG). By
    default it searches every file the person has in the project and every
    file shared with the project, with the current conversation's files
    first among close matches, and returns passages the model can cite:
    file, page, section, the artifact id to read more with
    core.artifact_read, the text, and ``project_file`` for another person's
    shared file.

Dependencies:
    - pydantic for tool parameter schema validation
    - ToolRegistry for built-in tool registration
    - core.rag_retrieve_context for scoped artifact chunk retrieval

Usage:
    Tool call: core.search_artifacts({"query": "What does the PDF say about refunds?"})

Notes:
    - Scope ``principal`` (the person's own files and the project's shared
      files) is the default; ``conversation`` narrows to the person's files
      in this conversation.
      Nothing in a turn's metadata or parameters reaches other people's
      private files.
    - The result is passages only: no chunk records (ids, hashes, labels)
      and no second copy of the text.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


class SearchArtifactsParams(BaseModel):
    """Parameters for searching indexed artifact chunks."""

    query: str = Field(..., description="Natural-language question or search query for artifact content")
    scope: Literal["conversation", "principal"] = Field(
        default="principal",
        description=(
            "principal (default): every file the person has in this project and the files shared with the "
            "project, this conversation's files first; conversation: only the person's files from this conversation"
        ),
    )
    artifact_ids: Optional[List[str]] = Field(
        default=None,
        description="Optional source artifact IDs to restrict retrieval to",
    )
    artifact_tags: Optional[List[str]] = Field(
        default=None,
        description="Optional artifact tags that narrow retrieval within the resolved scope",
    )
    top_k: Optional[int] = Field(
        default=None,
        ge=1,
        le=20,
        description="Maximum chunks to return. Defaults to artifact RAG configuration.",
    )
    token_budget: Optional[int] = Field(
        default=None,
        ge=1,
        le=12000,
        description="Approximate token budget for returned artifact context.",
    )


def _passage(chunk: Dict[str, Any], conversation_id: Optional[str], principal_id: str) -> Dict[str, Any]:
    """One passage as the model sees it: where it is, what it says, and whether it is another person's project file."""

    coordinates = chunk.get("coordinates") or {}
    page = coordinates.get("page_number")
    section = " > ".join(str(part) for part in (coordinates.get("heading_path") or []) if str(part).strip())
    passage: Dict[str, Any] = {
        "file": chunk.get("filename") or chunk.get("source_artifact_id"),
        "artifact_id": chunk.get("source_artifact_id"),
        "page": page,
        "section": section or None,
        "text": chunk.get("content_text") or "",
    }
    if coordinates.get("range"):
        passage["table_range"] = coordinates["range"]
    if conversation_id and chunk.get("conversation_id") == conversation_id:
        passage["this_conversation"] = True
    if chunk.get("shared") and str(chunk.get("principal_id") or "") != principal_id:
        passage["project_file"] = True
    return {k: v for k, v in passage.items() if v is not None}


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Execute scoped artifact RAG retrieval for an agent follow-up search."""

    parsed = SearchArtifactsParams(**(params or {}))
    motet = get_motet_context_optional()
    if motet is None:
        return {
            "status": "error",
            "error": "Motet context is required to search scoped artifacts",
        }

    from motet.core.commands.command_data_classes import RagRetrieveContextData
    from motet.core.commands.builtin.rag import rag_retrieve_context

    result = motet.do(
        rag_retrieve_context,
        data=RagRetrieveContextData(
            query_text=parsed.query,
            scope=parsed.scope,
            conversation_id=getattr(motet, "conversation_id", None),
            role="user",
            artifact_ids=parsed.artifact_ids,
            artifact_tags=parsed.artifact_tags,
            top_k=parsed.top_k,
            token_budget=parsed.token_budget,
        ),
    )
    if not isinstance(result, dict):
        result = {"chunks": []}

    conversation_id = getattr(motet, "conversation_id", None)
    principal_id = str(getattr(motet, "principal_id", "") or "")
    passages = [_passage(chunk, conversation_id, principal_id)
                for chunk in result.get("chunks") or [] if isinstance(chunk, dict)]
    return {
        "status": "ok",
        "scope": parsed.scope,
        "query": parsed.query,
        "passages": passages,
        "passage_count": len(passages),
        "next": _next_step(bool(passages)),
    }


def _next_step(found: bool) -> str:
    """What to do with the result; the tool to call as the model's tool list names it (``model_tool_name``)."""
    from ..name_hints import model_tool_name

    read = (f"call {model_tool_name('core.tool_call')} with tool_name \"core.artifact_read\" and parameters "
            "{\"artifact_id\": its artifact_id, \"page\": its page} (or \"section\")")
    if found:
        return (f"Cite a passage by its file and page. To read around a passage, {read}. If none answers it, "
                "search again with other words before saying the files do not say.")
    return f"No passage matched: try other words, or for a file you know, {read}."


def _format_observation(result: Dict[str, Any]) -> str:
    status = result.get("status", "unknown")
    count = int(result.get("passage_count") or 0)
    scope = result.get("scope") or "principal"
    return f"search_artifacts(status={status}, scope={scope}, passages={count})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.search_artifacts",
        description=(
            "Search the files the person has uploaded or attached in this project, and the files shared with "
            "the project (PDFs, documents, spreadsheets, transcripts), for passages that answer a question, "
            "including files from earlier conversations. Pass the question in your own words as query; pass "
            "artifact_ids to search particular files. Returns passages with file, page, section, artifact_id "
            "and text (project_file marks a file shared with the project), this conversation's files first; "
            "cite the file and page. To read around a passage, call "
            "core.artifact_read with its artifact_id and page or section. Do not use it for the public web; "
            "call core.web_search instead."
        ),
        func=run,
        tool_schema=SearchArtifactsParams,
        category="artifacts",
        observation_formatter=_format_observation,
        default_timeout_seconds=20.0,
        suggested_max_calls=3,
        cost_class="medium",
        keywords=[
            "artifact",
            "artifacts",
            "attachment",
            "attachments",
            "document",
            "documents",
            "file",
            "files",
            "pdf",
            "rag",
            "search artifacts",
            "source citation",
        ],
        presentation={"activity": "Searching your files"},
    )


__all__ = ["SearchArtifactsParams", "register", "run"]

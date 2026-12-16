"""
Motet - Artifact Search Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Unit tests for the agent-facing artifact search tool: it searches the
    person's own files in the project by default, never everyone's files
    (no parameter or turn metadata widens it), and returns passages with file,
    page, section and artifact id, not chunk records.

Dependencies:
    - pytest monkeypatch for MotetContext stubbing
    - motet.core.tools.builtin.search_artifacts for tool behavior

Usage:
    pytest tests/unit/core/tools/test_search_artifacts_tool.py

Notes:
    - These tests call the built-in tool function directly; distributed routing
      is covered by command and integration tests.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from typing import Any

from motet.core.tools.builtin import search_artifacts


class _MotetStub:
    def __init__(self, *, metadata: dict[str, Any] | None = None) -> None:
        self.metadata = metadata or {}
        self.conversation_id = "conv-1"
        self.principal_id = "ada"
        self.request_data = None

    def do(self, _command: Any, *, data: Any) -> dict[str, Any]:
        self.request_data = data
        return {
            "chunks": [
                {"source_artifact_id": "source-1", "filename": "policy.pdf", "content_text": "refund policy",
                 "conversation_id": "conv-1", "tenant_id": "acme", "content_hash": "h1",
                 "coordinates": {"page_number": 4, "heading_path": ["Refunds", "Timing"]}},
                {"source_artifact_id": "source-2", "filename": "terms.docx", "content_text": "older terms",
                 "conversation_id": "conv-0", "coordinates": {}, "principal_id": "ada", "shared": True},
                {"source_artifact_id": "source-3", "filename": "handbook.pdf", "content_text": "carry over",
                 "conversation_id": "conv-9", "coordinates": {}, "principal_id": "bob", "shared": True},
            ],
            "chunk_count": 2,
            "context_text": "[Source: policy.pdf] refund policy",
        }


def _captured_request_data(motet: _MotetStub) -> Any:
    assert motet.request_data is not None
    return motet.request_data


def test_search_artifacts_searches_the_persons_files_by_default(monkeypatch) -> None:  # noqa: ANN001
    motet = _MotetStub()
    monkeypatch.setattr(search_artifacts, "get_motet_context_optional", lambda: motet)

    result = search_artifacts.run({"query": "What does the PDF say about refunds?", "artifact_tags": ["policy"]})

    assert result["status"] == "ok" and result["scope"] == "principal"
    request_data = _captured_request_data(motet)
    assert request_data.scope == "principal"
    assert request_data.artifact_tags == ["policy"]
    assert request_data.conversation_id == "conv-1"  # ranks this conversation's files first


def test_search_artifacts_returns_citable_passages_not_chunk_records(monkeypatch) -> None:  # noqa: ANN001
    motet = _MotetStub()
    monkeypatch.setattr(search_artifacts, "get_motet_context_optional", lambda: motet)

    result = search_artifacts.run({"query": "refunds"})

    assert result["passages"] == [
        {"file": "policy.pdf", "artifact_id": "source-1", "page": 4, "section": "Refunds > Timing",
         "text": "refund policy", "this_conversation": True},
        {"file": "terms.docx", "artifact_id": "source-2", "text": "older terms"},  # shared, but the person's own
        {"file": "handbook.pdf", "artifact_id": "source-3", "text": "carry over", "project_file": True},
    ]
    assert result["passage_count"] == 3
    assert "chunks" not in result and "context_text" not in result
    assert '"core.artifact_read"' in result["next"] and "core__tool_call" in result["next"]


def test_search_artifacts_can_narrow_to_the_conversation(monkeypatch) -> None:  # noqa: ANN001
    motet = _MotetStub()
    monkeypatch.setattr(search_artifacts, "get_motet_context_optional", lambda: motet)

    result = search_artifacts.run({"query": "refunds", "scope": "conversation"})

    assert result["scope"] == "conversation"
    assert _captured_request_data(motet).scope == "conversation"


def test_no_metadata_or_parameter_widens_the_search_to_everyones_files(monkeypatch) -> None:  # noqa: ANN001
    motet = _MotetStub(metadata={"artifact_rag_scope": "project", "allow_broader_artifact_rag_scope": True})
    monkeypatch.setattr(search_artifacts, "get_motet_context_optional", lambda: motet)

    result = search_artifacts.run({"query": "Search the team's documents for refunds."})

    assert result["scope"] == "principal" and _captured_request_data(motet).scope == "principal"
    with pytest.raises(ValidationError):
        search_artifacts.run({"query": "refunds", "scope": "project"})

"""
Motet - Files Context Provider Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Unit tests for the Files stage of the context pipeline: nothing for a
    person with no indexed files, and otherwise the Files section and the file list (this
    conversation's files first, at most FILES_LISTED) before the person's
    latest message. Also the repository's FT.AGGREGATE reply parsing.

Dependencies:
    - pytest monkeypatch for the chunk repository
    - motet.core.orchestration.context.files_context, motet.core.rag.repository

Usage:
    pytest tests/unit/core/orchestration/test_files_context_provider.py -q

Notes:
    - The repository is a stub returning IndexedFile rows; names come from a stub artifact store.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.orchestration.context import files_context
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.rag.types import IndexedFile
from motet.core.types import AUTHORED_PROMPT_KEY, Message

pytestmark = pytest.mark.unit


class _Logger:
    def __getattr__(self, _name: str) -> Any:
        return lambda *a, **k: None


def _files(n: int) -> list[IndexedFile]:
    files = [IndexedFile(source_artifact_id=f"a{i}", conversation_id="c-old", content_type="application/pdf",
                         pages=10 + i, created_at=1_790_000_000.0 - i * 86_400) for i in range(n)]
    files.append(IndexedFile(source_artifact_id="here", conversation_id="c1",
                             content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                             created_at=1_780_000_000.0))
    return files


def _run(monkeypatch: pytest.MonkeyPatch, *, files: list[IndexedFile],
         names: dict | None = None) -> ContextPipelineState:
    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository",
                        lambda: SimpleNamespace(indexed_files=lambda **_k: files))
    store = SimpleNamespace(get_metadata=lambda aid, **_k: SimpleNamespace(
        metadata={"filename": (names or {}).get(aid, f"{aid}.pdf")}))
    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: store)
    motet = SimpleNamespace(metadata={}, tenant_id="acme", project_id="default",
                            principal_id="ada", conversation_id="c1",
                            stack=SimpleNamespace(config=SimpleNamespace(artifact_rag_enabled=True)))
    state = ContextPipelineState(messages=[Message(role="user", content="What does the agreement say?")])
    return files_context.FilesContextProvider().apply(state, data=None, motet=motet, logger=_Logger())


def test_a_person_without_indexed_files_gets_no_section(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _run(monkeypatch, files=[])
    assert len(state.messages) == 1 and state.context_info["files_total"] == 0


def test_the_files_section_lists_this_conversations_files_first_before_the_latest_message(
        monkeypatch: pytest.MonkeyPatch) -> None:
    state = _run(monkeypatch, files=_files(12))

    section, listing, user = state.messages
    assert user.role == "user"
    assert section.metadata[AUTHORED_PROMPT_KEY] is True and section.metadata["cache_volatile"]
    assert '"core.search_artifacts"' in section.content and '"core.artifact_read"' in section.content
    assert '"core.artifact_list"' in section.content
    assert AUTHORED_PROMPT_KEY not in listing.metadata  # names are data
    lines = listing.content.splitlines()
    assert lines[0] == "The person's files and the project's shared files (13):"
    assert lines[1].startswith("- here.pdf (Word document, ") and lines[1].endswith(
        "this conversation) artifact_id here")
    assert lines[2].startswith("- a0.pdf (PDF, 10 pages, ")
    assert len(lines) == 1 + files_context.FILES_LISTED + 1 and lines[-1] == "…and 3 more."
    assert state.context_info["files_listed"] == files_context.FILES_LISTED


def test_another_persons_shared_file_is_named_and_marked_a_project_file(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = IndexedFile(source_artifact_id="hb", conversation_id="c-x", content_type="application/pdf",
                         principal_id="bob", shared=True, created_at=1_790_000_000.0)
    mine_shared = IndexedFile(source_artifact_id="mine", conversation_id="c-x", content_type="application/pdf",
                              principal_id="ada", shared=True, created_at=1_789_000_000.0)
    listing = _run(monkeypatch, files=[shared, mine_shared], names={"hb": "handbook.pdf"}).messages[1].content

    assert "- handbook.pdf (PDF, 2026-09-21, project file) artifact_id hb" in listing
    assert "- mine.pdf (PDF, 2026-09-10) artifact_id mine" in listing  # shared, but the person's own


def test_a_list_failure_is_recorded_not_read_as_no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(**_k: Any) -> Any:
        raise RuntimeError("index unreachable")

    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: SimpleNamespace(indexed_files=_broken))
    motet = SimpleNamespace(metadata={}, tenant_id="acme", project_id="default",
                            principal_id="ada", conversation_id="c1", stack=None)
    state = files_context.FilesContextProvider().apply(
        ContextPipelineState(messages=[Message(role="user", content="hi")]), data=None, motet=motet, logger=_Logger())
    assert state.context_info["files_error"] == "index unreachable" and len(state.messages) == 1


def test_indexed_files_reads_the_aggregate_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.rag.repository import ArtifactChunkRepository

    repo = ArtifactChunkRepository.__new__(ArtifactChunkRepository)
    sent: dict = {}
    monkeypatch.setattr(repo, "ensure_index", lambda **_k: None, raising=False)
    monkeypatch.setattr(repo, "_portal_execute", lambda *cmd: sent.setdefault("cmd", cmd) and [
        2,
        [b"source_artifact_id", b"a2", b"conversation_id", b"c2", b"content_type", b"text/plain",
         b"pages", b"0", b"created_at", b"200"],
        [b"source_artifact_id", b"a1", b"conversation_id", b"c1", b"content_type", b"application/pdf",
         b"pages", b"7", b"created_at", b"100"],
    ], raising=False)

    files = repo.indexed_files(tenant_id="acme", project_id="default", principal_id="ada")

    assert [(f.source_artifact_id, f.pages, f.created_at) for f in files] == [("a2", 0, 200.0), ("a1", 7, 100.0)]
    cmd = sent["cmd"]
    assert cmd[0] == "FT.AGGREGATE" and "@principal_id:{ada}" in cmd[2] and "GROUPBY" in cmd

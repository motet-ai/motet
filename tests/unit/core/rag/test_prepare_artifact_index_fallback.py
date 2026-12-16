"""
Motet - Artifact Index Derived-Text Fallback Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-22

Description:
    Unit tests for ``core.prepare_artifact_index`` choosing between an
    upload's bytes and its derived text: a source whose strategy yields no
    chunks (a DOCX of scanned pages) is indexed from its derived text, and a
    PDF is indexed from its derived text (text layer plus OCR) rather than
    its text layer alone. A job whose embedding fails schedules a delayed
    retry of itself until its retries are spent.

Dependencies:
    - pytest monkeypatch for the Motet context and chunk repository
    - python-docx to build an image-only (empty) DOCX payload
    - motet.core.commands.builtin.rag for the command under test

Usage:
    pytest tests/unit/core/rag/test_prepare_artifact_index_fallback.py

Notes:
    - The repository and embedding service are fakes; the selector,
      strategies and routing are the real ones.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.commands.builtin import rag
from motet.core.commands.command_data_classes import PrepareArtifactIndexData

pytestmark = pytest.mark.unit

docx = pytest.importorskip("docx")

OCR_TEXT = "Invoice KX7-004418-B was paid on 3 March. The balance is zero."


class _Store:
    def __init__(self, metas: dict[str, Any], payloads: dict[str, bytes]) -> None:
        self.metas, self.payloads = metas, payloads

    def get_metadata(self, artifact_id: str) -> Any:
        return self.metas.get(artifact_id)

    def get(self, artifact_id: str) -> bytes | None:
        return self.payloads.get(artifact_id)

    def update_metadata(self, artifact_id: str, updates: dict[str, Any]) -> None:
        self.metas[artifact_id].metadata.update(updates)


class _Repository:
    written: list[Any] = []

    def __init__(self, **_: Any) -> None:
        pass

    def upsert_chunks(self, chunks: list[Any], embeddings: list[list[float]], *, replace_source: bool = True) -> int:
        _Repository.written = list(chunks)
        return len(chunks)


class _Embeddings:
    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * 4 for _ in texts]

    def get_embedding_dimension(self) -> int:
        return 4


class _BusyEmbeddings:
    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("Embedding server embed_text_batch request timed out after 60.0s")

    def get_embedding_dimension(self) -> int:
        return 4


def _meta(artifact_id: str, content_type: str, filename: str, *, source: str | None = None) -> Any:
    return SimpleNamespace(
        id=artifact_id, content_type=content_type, kind="derived_text" if source else "upload", tenant_id="acme",
        principal_id="ada", project_id="default", source_artifact_id=source, checksum_sha256="", bytes=0,
        created_at=1.0, expires_at=None, metadata={"filename": filename} if not source else {},
    )


class _Schedules:
    def __init__(self) -> None:
        self.created: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = []

    def create(self, target: str, target_data: dict[str, Any], schedule_type: str, **options: Any) -> dict[str, Any]:
        self.created.append((target, target_data, schedule_type, options))
        return {"schedule_id": "s1"}


def _run(monkeypatch: pytest.MonkeyPatch, content_type: str, filename: str, payload: bytes, *,
         embeddings: Any = None, schedules: Any = None, retry_attempt: int = 0) -> dict[str, Any]:
    store = _Store(
        {"src": _meta("src", content_type, filename), "der": _meta("der", "text/plain", "", source="src")},
        {"src": payload, "der": f"--- Page 1 (OCR) ---\n{OCR_TEXT}".encode()},
    )
    motet = SimpleNamespace(
        stack=SimpleNamespace(config=SimpleNamespace(artifact_rag_enabled=True, artifact_rag_chunk_size=2000,
                                                     artifact_rag_chunk_overlap=300)),
        artifact_store=store, tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c1",
        task_id="t1", _worker_context={"embedding_service": embeddings or _Embeddings()}, log_fields=lambda **kw: kw,
        schedules=schedules or _Schedules(),
    )
    monkeypatch.setattr(rag, "get_motet_context", lambda: motet)
    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", _Repository)
    _Repository.written = []
    data = PrepareArtifactIndexData(source_artifact_id="src", derived_artifact_id="der", force_reindex=True,
                                    retry_attempt=retry_attempt)
    _run.store = store  # type: ignore[attr-defined]
    return rag.prepare_artifact_index.__wrapped__(data)


def test_a_source_with_no_text_is_indexed_from_its_derived_text(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = io.BytesIO()
    docx.Document().save(buffer)  # pages that are pictures: no paragraphs for the structured strategy to read

    result = _run(monkeypatch, "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  "scanned.docx", buffer.getvalue())

    assert result["chunks_indexed"] == 1
    assert result["strategy_id"] == "text_default"
    assert result["derived_artifact_id"] == "der"
    assert _Repository.written[0].content_text == OCR_TEXT
    assert _Repository.written[0].coordinates.page_number == 1


def test_a_pdf_is_indexed_from_its_derived_text(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, "application/pdf", "scan.pdf", b"%PDF-1.4 scanned pages, no text layer")

    assert result["chunks_indexed"] == 1
    assert result["strategy_id"] == "text_default"
    assert result["derived_artifact_id"] == "der"
    assert _Repository.written[0].content_text == OCR_TEXT


def test_a_failed_embed_schedules_a_delayed_retry_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    schedules = _Schedules()

    with pytest.raises(RuntimeError, match="timed out"):
        _run(monkeypatch, "application/pdf", "scan.pdf", b"%PDF-1.4", embeddings=_BusyEmbeddings(),
             schedules=schedules)

    [(target, target_data, schedule_type, options)] = schedules.created
    assert (target, schedule_type) == ("core.prepare_artifact_index", "delayed")
    assert target_data == {"source_artifact_id": "src", "derived_artifact_id": "der", "strategy_id": None,
                           "force_reindex": True, "retry_attempt": 1}
    assert options["delay_seconds"] == rag.INDEX_RETRY_DELAYS_SECONDS[0]
    states = _run.store.metas["src"].metadata["prep_state_by_strategy"]  # type: ignore[attr-defined]
    assert set(states.values()) == {"prep_pending"}


def test_a_retry_waits_longer_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    schedules = _Schedules()

    with pytest.raises(RuntimeError):
        _run(monkeypatch, "application/pdf", "scan.pdf", b"%PDF-1.4", embeddings=_BusyEmbeddings(),
             schedules=schedules, retry_attempt=1)

    [(_, target_data, _, options)] = schedules.created
    assert target_data["retry_attempt"] == 2
    assert options["delay_seconds"] == rag.INDEX_RETRY_DELAYS_SECONDS[1] > rag.INDEX_RETRY_DELAYS_SECONDS[0]


def test_the_last_retry_schedules_nothing_and_marks_the_source_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    schedules = _Schedules()

    with pytest.raises(RuntimeError):
        _run(monkeypatch, "application/pdf", "scan.pdf", b"%PDF-1.4", embeddings=_BusyEmbeddings(),
             schedules=schedules, retry_attempt=len(rag.INDEX_RETRY_DELAYS_SECONDS))

    assert schedules.created == []
    states = _run.store.metas["src"].metadata["prep_state_by_strategy"]  # type: ignore[attr-defined]
    assert set(states.values()) == {"prep_failed"}

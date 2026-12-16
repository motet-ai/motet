"""
Motet - Derivation CPU work off the worker loop tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Unit tests that the CPU-bound steps of upload derivation and artifact
    preparation run through ``run_blocking_io``: non-PDF text extraction and
    image resizing in the derivation service, and document parsing in the
    office and structured DOCX preparation strategies. On a command portal
    that helper moves the call to a thread, so a large file does not hold the
    worker loop.

Dependencies:
    - python-docx / Pillow: real DOCX and PNG payloads
    - motet.core.media.derivation_service: text and image derivation
    - motet.core.artifacts.preparation.strategies: office and DOCX strategies

Usage:
    pytest tests/unit/core/media/test_derivation_off_loop.py

Notes:
    - ``run_blocking_io`` is replaced by a recorder that runs the call inline,
      so the tests check which calls are handed to it, not threading itself.
    - The artifact store is an in-memory stub.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.artifacts.preparation.models import ArtifactPayloadInfo
from motet.core.artifacts.preparation.strategy import ArtifactPrepContext
from motet.core.media import derivation_service

pytestmark = pytest.mark.unit

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _docx_bytes() -> bytes:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_heading("Retention", level=1)
    document.add_paragraph("Backups of the ledger database are retained for 35 days.")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _png_bytes() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (2400, 1600), "white").save(buffer, format="PNG")
    return buffer.getvalue()


class _Store:
    def __init__(self, payload: bytes, content_type: str) -> None:
        self.payload, self.content_type = payload, content_type
        self.put_calls: List[Dict[str, Any]] = []

    def get_metadata(self, artifact_id: str, **scope: Any) -> Any:
        return SimpleNamespace(content_type=self.content_type, metadata={"filename": "f"}, expires_at=None,
                               created_at=0.0)

    def get(self, artifact_id: str, **scope: Any) -> bytes:
        return self.payload

    def list(self, **kwargs: Any) -> List[Any]:
        return []

    def put(self, **kwargs: Any) -> str:
        self.put_calls.append(kwargs)
        return f"derived-{len(self.put_calls)}"


@pytest.fixture
def offloaded(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Names of the callables handed to ``run_blocking_io``, wherever it is imported from."""
    import motet.core.utils.async_helpers as async_helpers

    names: List[str] = []

    def recording_run_blocking_io(fn: Any, *args: Any, **kwargs: Any) -> Any:
        names.append(fn.__name__)
        return fn(*args, **kwargs)

    monkeypatch.setattr(async_helpers, "run_blocking_io", recording_run_blocking_io)
    monkeypatch.setattr(derivation_service, "run_blocking_io", recording_run_blocking_io)
    return names


def test_text_derivation_extracts_through_run_blocking_io(monkeypatch: pytest.MonkeyPatch,
                                                          offloaded: List[str]) -> None:
    store = _Store(_docx_bytes(), DOCX)
    monkeypatch.setattr(derivation_service, "get_artifact_store", lambda: store)

    result = derivation_service.derive_text_artifact("src", "acme")

    assert offloaded == ["extract_text_from_bytes"]
    assert result["status"] == "success" and "35 days" in store.put_calls[0]["payload"]


def test_image_derivation_resizes_through_run_blocking_io(monkeypatch: pytest.MonkeyPatch,
                                                          offloaded: List[str]) -> None:
    store = _Store(_png_bytes(), "image/png")
    monkeypatch.setattr(derivation_service, "get_artifact_store", lambda: store)

    result = derivation_service.derive_image_artifacts("src", "acme", derivation_names=["thumb"])

    assert offloaded == ["generate_image_derivations"]
    assert result["status"] == "success" and len(store.put_calls) == 1


def _prep_context(payload: bytes) -> ArtifactPrepContext:
    return ArtifactPrepContext(
        artifact=SimpleNamespace(id="artifact-1", kind="source", metadata={}, created_at=1.0),
        payload=payload,
        payload_info=ArtifactPayloadInfo(content_type=DOCX, extension=".docx", bytes=len(payload),
                                         filename="policy.docx", content_hash="source-hash"),
        source_artifact_id="source-1", tenant_id="acme", principal_id="ada", project_id="default",
        conversation_id="conv", config={"chunk_size": 256, "chunk_overlap": 0},
    )


def test_the_office_strategy_extracts_through_run_blocking_io(offloaded: List[str]) -> None:
    from motet.core.artifacts.preparation.strategies.office import OfficeDocumentPreparationStrategy

    context = _prep_context(_docx_bytes())
    strategy = OfficeDocumentPreparationStrategy()
    result = strategy.prepare(strategy.plan(context), context)

    assert offloaded == ["extract_text_from_bytes"]
    assert any("35 days" in chunk.content_text for chunk in result.chunks)


def test_the_docx_strategy_parses_through_run_blocking_io(offloaded: List[str]) -> None:
    from motet.core.artifacts.preparation.strategies.docx import DocxStructuredPreparationStrategy

    context = _prep_context(_docx_bytes())
    strategy = DocxStructuredPreparationStrategy()
    result = strategy.prepare(strategy.plan(context), context)

    assert offloaded == ["_parse_docx_blocks"]
    assert any("35 days" in chunk.content_text for chunk in result.chunks)

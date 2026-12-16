"""
Motet - Artifact RAG Chunker Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Unit tests for ADR-0110 text preparation chunking.

Dependencies:
    - motet.core.artifacts.preparation.strategies.text for text splitting behavior

Usage:
    pytest tests/unit/core/rag/test_chunker.py

Notes:
    - Tests avoid tokenizer dependencies and validate the worker-safe
      character-budget chunking implementation.
"""

from __future__ import annotations

from motet.core.artifacts.preparation.strategies.text import chunk_text_to_prepared_chunks


def test_chunk_text_preserves_identity_and_offsets() -> None:
    text = (
        "Page 1\n\n"
        + "\n\n".join(
            [
                "Paragraph with enough detail to exercise chunk boundaries and byte offsets. " * 3
                for _ in range(6)
            ]
        )
    )

    chunks = chunk_text_to_prepared_chunks(
        text,
        source_artifact_id="source-1",
        derived_artifact_id="derived-1",
        tenant_id="tenant-1",
        principal_id="principal-1",
        project_id="motet-1",
        conversation_id="conv-1",
        filename="sample.pdf",
        chunk_size=256,
        chunk_overlap=32,
        created_at=10.0,
        expires_at=20.0,
    )

    assert len(chunks) >= 2
    assert chunks[0].source_artifact_id == "source-1"
    assert chunks[0].derived_artifact_id == "derived-1"
    assert chunks[0].tenant_id == "tenant-1"
    assert chunks[0].conversation_id == "conv-1"
    assert chunks[0].filename == "sample.pdf"
    assert chunks[0].coordinates.byte_start == 0
    assert chunks[0].coordinates.byte_end > chunks[0].coordinates.byte_start
    assert chunks[0].prep_strategy_id == "text_default"
    assert chunks[0].content_hash


def test_chunk_text_returns_empty_for_blank_text() -> None:
    chunks = chunk_text_to_prepared_chunks(
        "   ",
        source_artifact_id="source-1",
        derived_artifact_id="derived-1",
        tenant_id="tenant-1",
        principal_id="principal-1",
        project_id="motet-1",
        conversation_id="conv-1",
    )

    assert chunks == []


def test_page_separators_set_the_page_and_leave_the_text() -> None:
    body = "Revenue rose eight percent on the northern routes, led by cold-chain freight. " * 4
    text = "\n\n".join(
        [
            f"--- Page 1 (Text Layer) ---\n{body}",
            "--- Page 2 (OCR) ---",  # a page with nothing on it
            f"--- Page 3 (Text Layer + OCR Supplement) ---\nInvoice KX7-004418-B.\n\n{body}",
        ]
    )

    chunks = chunk_text_to_prepared_chunks(
        text,
        source_artifact_id="source-1",
        derived_artifact_id=None,
        tenant_id="tenant-1",
        principal_id="principal-1",
        project_id="motet-1",
        conversation_id="conv-1",
        chunk_size=400,
        chunk_overlap=0,
    )

    assert [c.coordinates.page_number for c in chunks] == [1, 3]
    assert [c.chunk_index for c in chunks] == [0, 1]
    assert not any("--- Page" in c.content_text for c in chunks)
    assert chunks[0].content_text == body.strip()
    assert chunks[1].content_text.startswith("Invoice KX7-004418-B.")


def test_repeated_boilerplate_never_moves_a_chunk_to_a_later_page() -> None:
    """Chunks are found in order: a paragraph that repeats on every page does not jump to its last copy."""
    from motet.core.artifacts.preparation.strategies.text import chunk_text_to_prepared_chunks

    boiler = "The Supplier shall cooperate in good faith regarding the continuity of critical services. " * 6
    text = "\n\n".join(f"--- Page {n} (Text Layer) ---\n{n}. Clause {n}\n{boiler}\nUnique fact {n}." for n in range(1, 41))

    chunks = chunk_text_to_prepared_chunks(text, source_artifact_id="s", derived_artifact_id=None, tenant_id="t",
                                           principal_id="p", project_id="d", conversation_id="c",
                                           chunk_size=600, chunk_overlap=150)

    for chunk in chunks:
        facts = [int(w.rstrip(".")) for w in chunk.content_text.split() if w.rstrip(".").isdigit()]
        own = [n for n in facts if f"Unique fact {n}." in chunk.content_text or f"{n}. Clause {n}" in chunk.content_text]
        if own:
            assert chunk.coordinates.page_number in (min(own), max(own)), (chunk.chunk_index, own,
                                                                          chunk.coordinates.page_number)
    pages = [c.coordinates.page_number for c in chunks]
    assert pages == sorted(pages) and len(set(pages)) == 40

"""
Motet - Embedding input tests: a chunk's heading path leads its vector

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    What the embedding model reads for a chunk: the last three levels of
    its heading path, then its text; a chunk with no headings embeds its
    text alone; the stored text is untouched. The text strategy's chunk
    defaults fit the model's window.

Dependencies:
    - motet.core.artifacts.preparation.models: ``embedding_text``
    - motet.core.artifacts.preparation.strategies.text: the chunker

Usage:
    pytest tests/unit/core/artifacts/preparation/test_embedding_text.py -q
"""

from __future__ import annotations

import pytest

from motet.core.artifacts.preparation.models import EMBEDDING_HEADING_LEVELS, embedding_text
from motet.core.artifacts.preparation.strategies.text import (
    DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_SIZE, TEXT_STRATEGY_VERSION, chunk_text_to_prepared_chunks,
)

pytestmark = pytest.mark.unit

# Long enough that the carry-over paragraph starts a chunk of its own (a chunk is at least 256 characters).
DOC = "# Leave policy\n\n" + "Who it applies to and how it is read. " * 12 + "\n\n## Carry-over\n\n### Limits\n\n" \
      + "Up to 10 days of unused leave may be carried into the next year. " * 6


def _chunks(text: str, **kw):
    return chunk_text_to_prepared_chunks(text, source_artifact_id="s", derived_artifact_id=None, tenant_id="t",
                                         principal_id="p", project_id="m", conversation_id="c", **kw)


def test_the_heading_path_leads_the_embedding_input_and_the_stored_text_is_unchanged() -> None:
    chunks = _chunks(DOC, chunk_size=256, chunk_overlap=0)
    last = [c for c in chunks if "carried into the next year" in c.content_text][-1]
    assert last.coordinates.heading_path == ["Leave policy", "Carry-over", "Limits"]
    assert embedding_text(last) == "Leave policy > Carry-over > Limits\n" + last.content_text
    assert not last.content_text.startswith("Leave policy")


def test_a_deep_path_keeps_its_last_levels_and_no_path_is_the_text_alone() -> None:
    deep = "\n\n".join(f"{'#' * level} Level {level}" for level in range(1, 6)) + "\n\n" + "filler words here. " * 20 \
        + "\n\nThe body."
    chunk = [c for c in _chunks(deep, chunk_size=256, chunk_overlap=0) if "The body" in c.content_text][-1]
    assert embedding_text(chunk).split("\n")[0] == " > ".join(f"Level {level}" for level in range(6 - EMBEDDING_HEADING_LEVELS, 6))
    plain = _chunks("No headings here, just prose.", chunk_size=400, chunk_overlap=0)[0]
    assert embedding_text(plain) == plain.content_text


def test_the_default_chunk_fits_the_embedding_window_and_the_strategy_version_says_so() -> None:
    assert (DEFAULT_CHUNK_SIZE, DEFAULT_CHUNK_OVERLAP) == (2000, 300)
    assert TEXT_STRATEGY_VERSION == "1.4.0"
    long = "word " * 1000
    sizes = [len(c.content_text) for c in _chunks(long)]
    assert sizes and max(sizes) <= DEFAULT_CHUNK_SIZE + DEFAULT_CHUNK_OVERLAP  # a chunk is the window plus its overlap

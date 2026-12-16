"""
Motet - Attachment Content Provider Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Unit tests for the attachment stage of the context pipeline: each
    attachment on its own message, whole within the budgets, newest
    first, else its outline with how to search and read it; image pixels on the
    latest message only, every image named by its artifact id; a file not ready described by metadata; a file
    attached twice given content once.

Dependencies:
    - pytest; SimpleNamespace stand-ins for the artifact store and messages
    - motet.core.orchestration.context.attachment_content

Usage:
    pytest tests/unit/core/orchestration/test_attachment_content_provider.py -q

Notes:
    - Derived texts are found by ``find_derived`` on the stub store, keyed by source id.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

import pytest

from motet.core.artifacts import ArtifactKind
from motet.core.orchestration.context.attachment_content import AttachmentContentProvider, document_outline
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import MediaPart

pytestmark = pytest.mark.unit


class _Logger:
    def __getattr__(self, _name: str) -> Any:
        return lambda *a, **k: None


class _Store:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    def find_derived(self, *, source_artifact_id: str, kind: Any) -> Optional[Any]:
        if kind == ArtifactKind.DERIVED_TEXT and source_artifact_id in self.texts:
            return SimpleNamespace(id=f"d-{source_artifact_id}", content_type="text/plain")
        return None

    def get(self, artifact_id: str) -> Optional[str]:
        return self.texts.get(artifact_id.removeprefix("d-"))


def _msg(role: str, content: str, *files: str, ct: str = "application/pdf") -> Any:
    return SimpleNamespace(role=role, content=content, content_parts=None,
                           attachments=[{"artifact_id": f, "filename": f"{f}.pdf", "content_type": ct} for f in files])


def _run(messages: list[Any], texts: dict[str, str], *, inline: int = 16000,
         conversation: int = 48000) -> ContextPipelineState:
    motet = SimpleNamespace(
        metadata={}, artifact_store=_Store(texts), conversation_id="c1",
        log_fields=lambda **kw: kw,
        stack=SimpleNamespace(config=SimpleNamespace(artifact_rag_inline_tokens=inline,
                                                     artifact_rag_conversation_tokens=conversation)))
    state = ContextPipelineState(messages=messages)
    return AttachmentContentProvider().apply(state, data=None, motet=motet, logger=_Logger())


def _texts(msg: Any) -> list[str]:
    return [getattr(p, "text", "") for p in (msg.content_parts or [])]


_PAGED = "\n".join(f"--- Page {n} (Text Layer) ---\n{n}. Section {n}\nBody of page {n}. " + "x" * 400
                   for n in range(1, 121))


def test_each_attachment_stays_whole_on_the_message_it_was_sent_with() -> None:
    first = _msg("user", "here is the memo", "memo")
    reply = SimpleNamespace(role="assistant", content="ok", content_parts=None, attachments=[])
    latest = _msg("user", "and what does it say about Q3?")
    state = _run([first, reply, latest], {"memo": "Q3 revenue grew 12%."})

    assert any("Q3 revenue grew 12%." in t for t in _texts(first))
    assert latest.content_parts is None
    assert state.context_info["attachments_whole"] == ["memo"]


def test_a_document_over_the_inline_budget_is_outlined_with_how_to_read_the_rest() -> None:
    msg = _msg("user", "what is on page 81?", "msa")
    state = _run([msg], {"msa": _PAGED}, inline=1000)

    outline = next(t for t in _texts(msg) if "shown='outline'" in t)
    assert "msa.pdf is 120 pages" in outline
    assert "p.1: 1. Section 1\n" in outline and "p.120: 120. Section 120\n" in outline  # 60 of 120, evenly
    assert "(120 headings in all; read by page or section for the others)" in outline
    assert 'tool_name "core.artifact_read"' in outline and "core__tool_call" in outline
    assert "Opening:\n--- Page 1 (Text Layer) ---" in outline
    assert state.context_info["attachments_outlined"] == ["msa"]


def test_the_conversation_budget_goes_to_the_newest_attachment_first() -> None:
    older = _msg("user", "first file", "old")
    newer = _msg("user", "second file", "new")
    state = _run([older, newer], {"old": "o" * 3000, "new": "n" * 3000}, inline=1000, conversation=1000)

    assert state.context_info["attachments_whole"] == ["new"]
    assert state.context_info["attachments_outlined"] == ["old"]
    assert any("shown='outline'" in t for t in _texts(older))


def test_a_file_attached_twice_gets_its_content_once_on_the_newest_message() -> None:
    first = _msg("user", "memo", "memo")
    again = _msg("user", "same memo again", "memo")
    _run([first, again], {"memo": "Q3 revenue grew 12%."})

    assert first.content_parts is None
    assert sum("Q3 revenue" in t for t in _texts(again)) == 1


def test_a_file_without_text_yet_is_described_by_its_metadata() -> None:
    msg = _msg("user", "read this scan", "scan")
    _run([msg], {})
    assert any("content_status='pending_text_extraction'" in t for t in _texts(msg))


def test_an_image_is_shown_on_the_latest_message_only() -> None:
    earlier = _msg("user", "a photo", "p1", ct="image/png")
    latest = _msg("user", "and this one", "p2", ct="image/png")
    _run([earlier, latest], {})

    assert not [p for p in earlier.content_parts if isinstance(p, MediaPart)]
    assert [p.artifact_id for p in latest.content_parts if isinstance(p, MediaPart)] == ["p2"]


def test_every_attached_image_is_named_by_its_artifact_id() -> None:
    """The model can pass an attached image to a tool: the shown one and an earlier one."""
    earlier = _msg("user", "a photo", "p1", ct="image/png")
    latest = _msg("user", "make both cartoons", "p2", ct="image/png")
    _run([earlier, latest], {})

    earlier_labels = [t for t in _texts(earlier) if t.startswith("<attachment")]
    latest_labels = [t for t in _texts(latest) if t.startswith("<attachment")]
    assert len(earlier_labels) == 1 and "artifact_id='p1'" in earlier_labels[0]
    assert "shown='label'" in earlier_labels[0]
    assert len(latest_labels) == 1 and "artifact_id='p2'" in latest_labels[0]
    assert "shown='image'" in latest_labels[0]
    # The label comes before the image it names.
    kinds = ["media" if isinstance(p, MediaPart) else getattr(p, "text", "")[:11] for p in latest.content_parts]
    assert kinds.index("<attachment") < kinds.index("media")


def test_an_outline_without_pages_lists_headings() -> None:
    size, body = document_outline("# Leave\nText.\n## Carry-over\nMore.\n# Payroll\nEnd.")
    assert size.endswith("characters") and "Contents:\nLeave\nCarry-over\nPayroll" in body

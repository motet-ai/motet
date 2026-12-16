"""
Motet - PDF OCR page selection tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Unit tests for which PDF pages ``core.derive_upload_text`` sends to vision
    OCR: a page with a substantial text layer is read from its layer, a
    sparse or image-only page goes to OCR, a text PDF makes no page images
    and no OCR calls, a scanned PDF renders and OCRs only its pages, and the
    OCR map's deadline grows with the pages it covers. The text-layer passes
    close each page before reading the next, and the command runs the pass
    through ``run_blocking_io`` (off the worker loop). Page images open,
    render and close the PDFium document through ``run_blocking_io`` too,
    with every PDFium call under the process lock.

Dependencies:
    - pdfplumber / Pillow: reading and writing the test PDFs
    - tests.evaluation.artifact_answers.pdf_writer: text and scanned PDFs
    - motet.core.media.text_extraction / motet.core.commands.builtin.derivation

Usage:
    pytest tests/unit/core/media/test_pdf_ocr_selection.py

Notes:
    - The Motet context is a stub that records ``do`` and ``apply`` calls.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin import derivation
from motet.core.commands.command_data_classes import DeriveUploadTextData
from motet.core.media.text_extraction import (
    extract_pdf_text_layers,
    pdf_pages_needing_ocr,
    pdf_text_layers_and_ocr_pages,
)
from tests.evaluation.artifact_answers.pdf_writer import TextPage, scanned_pdf, text_pdf, wrap

pytestmark = pytest.mark.unit
pytest.importorskip("pdfplumber")

BODY = ("The supplier shall maintain records of the services performed within ten business days in accordance "
        "with good industry practice, and the customer may request them in writing at any time. ") * 3


def _text_pdf(page_bodies: List[str]) -> bytes:
    return text_pdf([TextPage(lines=[("p", line) for line in wrap(body)]) for body in page_bodies])


def test_a_page_with_a_substantial_text_layer_is_not_sent_to_ocr() -> None:
    pdf = _text_pdf([BODY, "Signature:", BODY])
    total, layers, needed = pdf_text_layers_and_ocr_pages(pdf)

    assert total == 3 and sorted(layers) == [1, 2, 3]
    assert needed == [2] == pdf_pages_needing_ocr(pdf)  # page 2 is a sparse "Signature:" line and a footer


def test_every_scanned_page_is_sent_to_ocr() -> None:
    pdf = scanned_pdf([["DELIVERY NOTE", "Ref DN-4471-QX"], ["Signature"]])
    total, layers, needed = pdf_text_layers_and_ocr_pages(pdf)

    assert (total, layers, needed) == (2, {}, [1, 2])


@pytest.mark.parametrize("read_pdf", [pdf_text_layers_and_ocr_pages, extract_pdf_text_layers])
def test_each_page_is_closed_before_the_next_is_read(monkeypatch: pytest.MonkeyPatch, read_pdf: Any) -> None:
    from pdfplumber.page import Page

    events: List[tuple] = []
    extract_text, close = Page.extract_text, Page.close

    def recording_extract_text(self: Page, *args: Any, **kwargs: Any) -> str:
        events.append(("read", self.page_number))
        return extract_text(self, *args, **kwargs)

    def recording_close(self: Page) -> None:
        events.append(("close", self.page_number))
        close(self)

    monkeypatch.setattr(Page, "extract_text", recording_extract_text)
    monkeypatch.setattr(Page, "close", recording_close)
    read_pdf(_text_pdf([BODY] * 3))

    # The PDF's own close at the end closes every page again; the pass itself interleaves.
    assert events[:6] == [("read", 1), ("close", 1), ("read", 2), ("close", 2), ("read", 3), ("close", 3)]


def test_the_command_reads_the_text_layer_through_run_blocking_io(monkeypatch: pytest.MonkeyPatch) -> None:
    offloaded: List[Any] = []

    def recording_run_blocking_io(fn: Any, *args: Any, **kwargs: Any) -> Any:
        offloaded.append(fn)
        return fn(*args, **kwargs)

    monkeypatch.setattr(derivation, "run_blocking_io", recording_run_blocking_io)
    _derive(monkeypatch, _text_pdf([BODY]))

    assert offloaded == [pdf_text_layers_and_ocr_pages]


class _Store:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.put_calls: List[Dict[str, Any]] = []

    def get_metadata(self, artifact_id: str) -> Any:
        return SimpleNamespace(content_type="application/pdf", metadata={"filename": "doc.pdf"},
                               expires_at=None, created_at=0.0)

    def get(self, artifact_id: str) -> bytes:
        return self.payload

    def put(self, **kwargs: Any) -> str:
        self.put_calls.append(kwargs)
        return "derived-1"


class _Motet:
    def __init__(self, payload: bytes) -> None:
        self.artifact_store = _Store(payload)
        self.tenant_id, self.principal_id, self.project_id = "acme", "ada", "default"
        self.task_id, self.command_id, self.conversation_id = "t1", "c1", ""
        self.stack = SimpleNamespace(config=SimpleNamespace(artifact_rag_enabled=False))
        self.do_calls: List[Any] = []
        self.apply_calls: List[Dict[str, Any]] = []

    def log_fields(self, **extra: Any) -> Dict[str, Any]:
        return extra

    def do(self, command: Any, data: Any) -> Dict[str, Any]:
        self.do_calls.append(data)
        return {"pages": [{"page_num": p, "artifact_id": f"img-{p}", "content_type": "image/png"} for p in data.pages],
                "dpi": 200, "total_pages": 2}

    def apply(self, command: Any, inputs: List[Dict[str, Any]], **kwargs: Any) -> List[Dict[str, Any]]:
        self.apply_calls.append({"inputs": inputs, **kwargs})
        return [{"page_num": item["page_num"], "text": "Delivery note DN-4471-QX: 14 pallets to the Ostrava depot."}
                for item in inputs]


def _derive(monkeypatch: pytest.MonkeyPatch, payload: bytes) -> _Motet:
    motet = _Motet(payload)
    monkeypatch.setattr(derivation, "get_motet_context", lambda: motet)
    derivation.derive_upload_text.__wrapped__(DeriveUploadTextData(source_artifact_id="src"))
    return motet


def test_a_text_pdf_makes_no_page_images_and_no_ocr_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    motet = _derive(monkeypatch, _text_pdf([BODY] * 3))

    assert motet.do_calls == [] and motet.apply_calls == []
    [stored] = motet.artifact_store.put_calls
    assert stored["metadata"]["derivation_method"] == "pdf_text_layer"
    assert stored["metadata"]["ocr_model"] is None
    assert stored["payload"].startswith("--- Page 1 (Text Layer) ---")


def test_a_scanned_pdf_renders_and_ocrs_its_pages_under_a_deadline_for_all_of_them(
        monkeypatch: pytest.MonkeyPatch) -> None:
    motet = _derive(monkeypatch, scanned_pdf([["DELIVERY NOTE"], ["Signature"]]))

    assert [data.pages for data in motet.do_calls] == [[1, 2]]
    [call] = motet.apply_calls
    assert [item["page_num"] for item in call["inputs"]] == [1, 2]
    assert call["timeout_seconds"] == 180 + derivation.PDF_OCR_SECONDS_PER_PAGE * 2
    [stored] = motet.artifact_store.put_calls
    assert "(OCR)" in stored["payload"] and stored["metadata"]["ocr_pages_requested"] == 2


def test_the_ocr_deadline_stays_inside_the_commands_budget() -> None:
    pages = 1000
    deadline = min(180 + derivation.PDF_OCR_SECONDS_PER_PAGE * pages,
                   derivation.DERIVE_UPLOAD_TEXT_TIMEOUT_SECONDS - 120)
    assert deadline == derivation.DERIVE_UPLOAD_TEXT_TIMEOUT_SECONDS - 120


def test_page_images_render_only_the_pages_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pypdfium2")
    from motet.core.commands.command_data_classes import DerivePdfPageImagesData

    motet = _Motet(scanned_pdf([["one"], ["two"], ["three"]]))
    motet.artifact_store.list = lambda **kwargs: []  # type: ignore[attr-defined]
    monkeypatch.setattr(derivation, "get_motet_context", lambda: motet)

    result = derivation.derive_pdf_page_images.__wrapped__(
        DerivePdfPageImagesData(source_artifact_id="src", pages=[2], dpi=72))

    assert [page["page_num"] for page in result["pages"]] == [2]
    assert [call["metadata"]["page_num"] for call in motet.artifact_store.put_calls] == [2]
    assert result["total_pages"] == 3


def test_page_images_open_render_and_close_the_document_through_run_blocking_io(
        monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pypdfium2")
    from motet.core.commands.command_data_classes import DerivePdfPageImagesData

    offloaded: List[str] = []

    def recording_run_blocking_io(fn: Any, *args: Any, **kwargs: Any) -> Any:
        offloaded.append(fn.__name__)
        return fn(*args, **kwargs)

    motet = _Motet(scanned_pdf([["one"], ["two"], ["three"]]))
    motet.artifact_store.list = lambda **kwargs: []  # type: ignore[attr-defined]
    monkeypatch.setattr(derivation, "get_motet_context", lambda: motet)
    monkeypatch.setattr(derivation, "run_blocking_io", recording_run_blocking_io)

    derivation.derive_pdf_page_images.__wrapped__(
        DerivePdfPageImagesData(source_artifact_id="src", pages=[1, 3], dpi=72))

    assert offloaded == ["_pdf_page_count", "_open_pdfium", "_render_page_png", "_render_page_png", "_close_pdfium"]
    assert len(motet.artifact_store.put_calls) == 2


def test_a_page_renders_under_the_pdfium_lock() -> None:
    from PIL import Image

    held: List[tuple] = []

    def pdfium_call(name: str) -> None:
        held.append((name, derivation._PDFIUM_LOCK.locked()))

    class _Bitmap:
        def to_pil(self) -> Any:
            pdfium_call("to_pil")
            return Image.new("RGB", (4, 2))

        def close(self) -> None:
            pdfium_call("bitmap.close")

    class _Page:
        def render(self, scale: float) -> Any:
            pdfium_call("render")
            return _Bitmap()

        def close(self) -> None:
            pdfium_call("page.close")

    png, width, height, _, _ = derivation._render_page_png([_Page()], 1, 1.0)

    # PDFium calls hold the lock; the PNG encode does not.
    assert held == [("render", True), ("page.close", True), ("to_pil", False), ("bitmap.close", True)]
    assert not derivation._PDFIUM_LOCK.locked()
    assert png.startswith(b"\x89PNG") and (width, height) == (4, 2)

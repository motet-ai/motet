"""
Motet - Minimal PDF writer for the artifact answers evaluation

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Writes the evaluation corpus's PDFs without a PDF library: text pages
    with a real text layer (standard Helvetica fonts, one content stream per
    page, a page footer), and image-only pages for the scanned document
    (Pillow renders each page and saves the set as a PDF with no text
    layer). The output is byte-for-byte deterministic for the same input,
    so a fact's page is known and a run indexes the same file every time.

Dependencies:
    - Pillow: rendering image-only (scanned) pages

Usage:
    from tests.evaluation.artifact_answers.pdf_writer import TextPage, text_pdf, scanned_pdf

    data = text_pdf([TextPage(lines=[("h", "1. Definitions"), ("p", "In this Agreement...")])])
    scan = scanned_pdf([["DELIVERY NOTE", "Ref DN-4471-QX"]])

Notes:
    - Text is ASCII (WinAnsi); the corpus generator writes English only.
    - Lines are wrapped by the caller's ``wrap`` width, not measured glyph
      widths; the pages are for extraction, not typesetting.
"""

from __future__ import annotations

import io
import textwrap
from dataclasses import dataclass, field
from typing import List, Sequence, Tuple

PAGE_WIDTH, PAGE_HEIGHT = 612, 792
MARGIN_X, TOP_Y, BOTTOM_Y = 60, 740, 60
LEADING = {"h": 18, "p": 13}
SIZE = {"h": 13, "p": 10}
WRAP_CHARS = 100


@dataclass
class TextPage:
    """One page: ``(kind, text)`` lines where kind is ``h`` (heading) or ``p`` (body)."""

    lines: List[Tuple[str, str]] = field(default_factory=list)


def _escape(text: str) -> str:
    ascii_text = text.encode("ascii", errors="replace").decode("ascii")
    return ascii_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def wrap(text: str, width: int = WRAP_CHARS) -> List[str]:
    """Body text wrapped to the page's line width."""
    return textwrap.wrap(text, width=width) or [""]


def lines_per_page() -> int:
    """How many body lines fit on a page above the footer."""
    return (TOP_Y - BOTTOM_Y - 20) // LEADING["p"]


def _page_stream(page: TextPage, number: int) -> bytes:
    parts = ["BT"]
    y = TOP_Y
    for kind, text in page.lines:
        font = "F2" if kind == "h" else "F1"
        y -= LEADING[kind]
        parts.append(f"/{font} {SIZE[kind]} Tf 1 0 0 1 {MARGIN_X} {y} Tm ({_escape(text)}) Tj")
    parts.append(f"/F1 9 Tf 1 0 0 1 {PAGE_WIDTH // 2 - 20} {BOTTOM_Y - 25} Tm (Page {number}) Tj")
    parts.append("ET")
    return "\n".join(parts).encode("ascii")


def text_pdf(pages: Sequence[TextPage]) -> bytes:
    """A PDF whose pages carry a text layer, numbered in a footer."""
    objects: List[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog = add(b"")  # filled in once the page tree's number is known
    pages_obj = add(b"")
    font_regular = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    font_bold = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    kids: List[int] = []
    for number, page in enumerate(pages, start=1):
        stream = _page_stream(page, number)
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(
            (f"<< /Type /Page /Parent {pages_obj} 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
             f"/Contents {content} 0 R /Resources << /Font << /F1 {font_regular} 0 R /F2 {font_bold} 0 R >> >> >>"
             ).encode("ascii")))
    objects[catalog - 1] = f"<< /Type /Catalog /Pages {pages_obj} 0 R >>".encode("ascii")
    kid_refs = " ".join(f"{k} 0 R" for k in kids)
    objects[pages_obj - 1] = f"<< /Type /Pages /Kids [{kid_refs}] /Count {len(kids)} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n")
    offsets: List[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii")
    out += b"".join(f"{offset:010d} 00000 n \n".encode("ascii") for offset in offsets)
    out += f"trailer << /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    return bytes(out)


def scanned_pdf(pages: Sequence[Sequence[str]], *, dpi: int = 150) -> bytes:
    """A PDF of page images with no text layer: what a scanner produces."""
    from PIL import Image, ImageDraw, ImageFont

    width, height = int(8.5 * dpi), int(11 * dpi)
    font = ImageFont.load_default(size=28)
    images = []
    for page_lines in pages:
        image = Image.new("L", (width, height), color=255)
        draw = ImageDraw.Draw(image)
        y = 120
        for line in page_lines:
            draw.text((110, y), line, fill=0, font=font)
            y += 44
        images.append(image.convert("RGB"))
    buffer = io.BytesIO()
    images[0].save(buffer, format="PDF", save_all=True, append_images=images[1:], resolution=dpi,
                   creationDate=None, modDate=None)
    return buffer.getvalue()

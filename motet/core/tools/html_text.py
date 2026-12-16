"""
Motet - HTML to Readable Text

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Turns an HTML page into the text a reader sees, in light Markdown, so
    ``core.http_get`` hands the model a page's words rather than its markup.
    A typical article page is a fifth to a tenth of its HTML as text.

    - Scripts, styles, ``noscript``, ``svg``, ``template``, ``iframe`` and
      ``canvas`` are dropped, and so is the ``head`` except its ``title``.
    - Headings become ``#`` lines, list items ``- `` lines, links
      ``[text](absolute url)``, table cells are joined with `` | `` and
      ``pre`` blocks keep their spacing inside a fenced block. Other
      whitespace collapses.
    - Block elements start a new line; there is never more than one blank
      line in a row.

Dependencies:
    - html.parser: the standard library's tolerant HTML tokenizer
    - urllib.parse: absolute link addresses

Usage:
    from motet.core.tools.html_text import html_to_text, looks_like_html

    if looks_like_html(content_type, body):
        title, text = html_to_text(body, base_url="https://example.com/a/")

Notes:
    - Standard library only: the worker boot path imports this module.
    - It reads the markup as served; a page that builds itself in
      JavaScript reads as its empty shell (``core.http_get_browser``
      renders those).
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import List, Optional, Tuple
from urllib.parse import urljoin

_SKIPPED = frozenset({"script", "style", "noscript", "svg", "template", "iframe", "canvas", "head", "object"})
_BLOCKS = frozenset({
    "address", "article", "aside", "blockquote", "body", "dd", "details", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "header", "hr", "html", "li", "main", "nav", "ol", "p",
    "section", "summary", "table", "tbody", "thead", "tfoot", "tr", "ul", "h1", "h2", "h3", "h4", "h5", "h6",
    "pre", "caption",
})
# What may sit inside <head>. Any other start tag ends the head, as a browser's parser does: </head> is optional.
_IN_HEAD = frozenset({"title", "meta", "link", "base", "script", "style", "noscript", "template"})
_TIGHT = frozenset({"li", "tr", "dt", "dd"})  # start a line, no blank line between them
_VOID = frozenset({"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"})
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_HTML_START = re.compile(rb"^\s*(?:<!--.*?-->\s*)*<(?:!doctype\s+html|html)[\s>]", re.IGNORECASE | re.DOTALL)
_SPACES = re.compile(r"[ \t\r\f\v\n]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_PRE_OPEN, _PRE_CLOSE = "\x02", "\x03"
_PRE_BLOCK = re.compile(f"({_PRE_OPEN}.*?{_PRE_CLOSE})", re.DOTALL)


def looks_like_html(content_type: str, body: bytes) -> bool:
    """True for an HTML content type, or no content type and a body that opens as an HTML document."""
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    if kind:
        return kind in _HTML_TYPES
    return bool(_HTML_START.match(body[:2048]))


class _Reader(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.out: List[str] = []
        self.title: List[str] = []
        self.skip = 0  # depth inside dropped elements
        self.in_head = False  # inside a <head> not yet closed; counted in ``skip``
        self.in_title = False
        self.pre = 0
        self.links: List[Tuple[Optional[str], int]] = []  # (href, position in out where its text starts)
        self.cells = 0  # cells begun in the current row

    def _break(self, tag: str) -> None:
        self.out.append("\n" if tag in _TIGHT else "\n\n")

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if self.in_head and self.skip == 1 and tag not in _IN_HEAD:
            # The page left </head> out: the head ends here and whatever it left open ends with it.
            self.in_head = False
            self.in_title = False
            self.skip = 0
        if tag == "title" and not self.title:
            self.in_title = True
            return
        if tag in _SKIPPED:
            if tag not in _VOID:
                self.skip += 1
                if tag == "head":
                    self.in_head = True
            return
        if self.skip:
            return
        if tag == "br":
            self.out.append("\n")
            return
        if tag in _BLOCKS:
            self._break(tag)
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.out.append("#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("- ")
        elif tag == "pre":
            if not self.pre:
                self.out.append(_PRE_OPEN)
            self.pre += 1
        elif tag == "tr":
            self.cells = 0
        elif tag in ("td", "th"):
            if self.cells:
                self.out.append(" | ")
            self.cells += 1
        elif tag == "a":
            href = dict(attrs).get("href")
            self.links.append((href, len(self.out)))

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
            return
        if tag in _SKIPPED:
            if tag == "head":
                if self.in_head:
                    self.in_head = False
                    self.skip = 0
            elif tag not in _VOID and self.skip:
                self.skip -= 1
            return
        if self.skip:
            return
        if tag == "a" and self.links:
            href, start = self.links.pop()
            text = _SPACES.sub(" ", "".join(self.out[start:])).strip()
            href = (href or "").strip()
            if text and href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self.out[start:] = [f"[{text}]({urljoin(self.base_url, href)})"]
            return
        if tag == "pre" and self.pre:
            self.pre -= 1
            if not self.pre:
                self.out.append(_PRE_CLOSE)
        if tag in _BLOCKS and tag not in _TIGHT:
            self._break(tag)

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title.append(data)
            return
        if self.skip:
            return
        if self.pre:
            self.out.append(data.replace(_PRE_OPEN, "").replace(_PRE_CLOSE, ""))
        else:
            self.out.append(_SPACES.sub(" ", data))


def html_to_text(html: str, *, base_url: str = "") -> Tuple[str, str]:
    """The page's ``(title, text)``: its readable text in light Markdown, links made absolute."""
    reader = _Reader(base_url)
    reader.feed(html)
    reader.close()
    if reader.pre:  # a pre the page never closed
        reader.out.append(_PRE_CLOSE)
    parts = []
    for part in _PRE_BLOCK.split("".join(reader.out)):
        if part.startswith(_PRE_OPEN):
            parts.append("\n```\n" + part[1:-1].strip("\n") + "\n```\n")
        else:
            parts.append("\n".join(line.strip() for line in part.split("\n")))
    text = _BLANK_LINES.sub("\n\n", "".join(parts)).strip()
    title = _SPACES.sub(" ", "".join(reader.title)).strip()
    return title, text


__all__ = ["html_to_text", "looks_like_html"]

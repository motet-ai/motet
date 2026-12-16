"""
Motet - Developer Docs Sections

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    The documentation as the search reads it: every page cut at its second-
    and third-level headings into sections of plain text. Both halves of the
    docs search work on these sections. The word half ranks pages by the
    words of their sections, and the meaning half holds one vector per
    section, so a result can name the heading to read.

Dependencies:
    - motet.core.developer_docs.corpus: the pages and their headings
    - hashlib: the corpus digest an index is versioned by

Usage:
    from motet.core.developer_docs.sections import corpus_sections

    corpus = corpus_sections()
    for section in corpus.sections:
        print(section.doc_id, section.heading, len(section.text))
    print(corpus.digest)        # changes when any page's text changes

Notes:
    - A page's text before its first second-level heading is its lead section
      (``heading`` is None).
    - The sections are held in memory and read again when a page's file
      changes (its size or modification time).
    - Text is plain: no code fences' marks, link targets, table pipes or
      emphasis marks. Code inside a fence stays, since commands and setting
      names are what people search for.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .corpus import _iter_headings, list_all_docs

# Sections are cut at these heading levels; deeper headings stay inside their section.
_SECTION_LEVELS = (2, 3)
# The text one section gives the embedding model, in characters. A longer section's start stands for it.
SECTION_EMBED_CHARS = 2400

_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_FENCE_RE = re.compile(r"^\s*(```|~~~).*$", re.M)
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADING_MARK_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.M)
_TABLE_RULE_RE = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$", re.M)
_EMPHASIS_RE = re.compile(r"\*\*|__|`")
_WS_RE = re.compile(r"\s+")


def plain_text(markdown: str) -> str:
    """``markdown`` as a reader sees it: no fence marks, link targets, table pipes or emphasis marks."""
    text = _COMMENT_RE.sub(" ", markdown or "")
    text = _FENCE_RE.sub(" ", text)
    text = _TABLE_RULE_RE.sub(" ", text)
    text = _IMAGE_RE.sub(r"\1", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _HEADING_MARK_RE.sub("", text)
    text = _EMPHASIS_RE.sub("", text)
    return text.replace("|", " ")


def plain_heading(title: str) -> str:
    """A heading without its emphasis marks and backticks."""
    return _EMPHASIS_RE.sub("", title or "").strip()


@dataclass(frozen=True)
class DocSection:
    """One section of one page: the page, its heading (None for the page's lead) and its plain text."""

    doc_id: str
    title: str
    heading: Optional[str]
    text: str
    # The deeper headings inside this section, in order: a reader can start at one of them.
    subheadings: Tuple[str, ...] = ()

    @property
    def embed_text(self) -> str:
        """What the embedding model reads for this section: the page, the heading, then the text."""
        head = self.title if not self.heading else f"{self.title}: {self.heading}"
        return f"{head}\n{self.text[:SECTION_EMBED_CHARS]}"


@dataclass(frozen=True)
class DocsCorpus:
    """Every section of every page, with a digest of their text."""

    sections: Tuple[DocSection, ...]
    digest: str


def page_sections(doc_id: str, title: str, markdown: str) -> List[DocSection]:
    """Cut one page into its sections."""
    headings = _iter_headings(markdown)
    cuts = [(offset, heading) for offset, level, heading in headings if level in _SECTION_LEVELS]
    deeper = [(offset, plain_heading(heading)) for offset, level, heading in headings if level > max(_SECTION_LEVELS)]
    bounds: List[Tuple[int, int, Optional[str]]] = []
    first = cuts[0][0] if cuts else len(markdown)
    bounds.append((0, first, None))
    for index, (offset, raw_heading) in enumerate(cuts):
        until = cuts[index + 1][0] if index + 1 < len(cuts) else len(markdown)
        bounds.append((offset, until, plain_heading(raw_heading)))
    sections: List[DocSection] = []
    for start, end, heading in bounds:
        text = _WS_RE.sub(" ", plain_text(markdown[start:end])).strip()
        if heading is None and not text:
            continue
        sections.append(DocSection(doc_id=doc_id, title=title, heading=heading, text=text,
                                   subheadings=tuple(name for at, name in deeper if start <= at < end)))
    return sections


_cache: Optional[Tuple[Tuple[Tuple[str, int, int], ...], DocsCorpus]] = None


def corpus_sections() -> DocsCorpus:
    """Every page's sections, read once and again only when a page's file changes."""
    global _cache
    docs = list_all_docs()
    stamps: List[Tuple[str, int, int]] = []
    for meta in docs:
        try:
            stat = meta.path.stat()
        except OSError:
            continue
        stamps.append((str(meta.path), stat.st_size, stat.st_mtime_ns))
    signature = tuple(stamps)
    if _cache is not None and _cache[0] == signature:
        return _cache[1]
    sections: List[DocSection] = []
    digest = hashlib.sha256()
    for meta in docs:
        try:
            markdown = meta.path.read_text(encoding="utf-8")
        except OSError:
            continue
        for section in page_sections(meta.id, meta.title, markdown):
            sections.append(section)
            digest.update(f"{section.doc_id}\x00{section.heading or ''}\x00{section.embed_text}\x01".encode("utf-8"))
    corpus = DocsCorpus(sections=tuple(sections), digest=digest.hexdigest()[:24])
    _cache = (signature, corpus)
    return corpus


__all__ = ["DocSection", "DocsCorpus", "SECTION_EMBED_CHARS", "corpus_sections", "page_sections", "plain_heading",
           "plain_text"]

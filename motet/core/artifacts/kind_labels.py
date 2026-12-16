"""
Motet - File Kind Labels

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The short, person-readable kind of an uploaded file ("PDF", "Word
    document", "spreadsheet", "slides", "text", "image", "video", "audio")
    from its content type, for the turn's file list and core.artifact_list,
    and the kinds a list can be filtered by. ``is_text_content_type`` says
    whether a payload's bytes are its text (text, JSON, XML, YAML, script),
    for reading a file as it is and indexing a shared file from a chat.

Dependencies:
    - none (pure mapping)

Usage:
    from motet.core.artifacts.kind_labels import file_kind

    file_kind("application/pdf")  # "PDF"
    is_text_content_type("application/json; charset=utf-8")  # True

Notes:
    - An unknown content type is its own label; an empty one is "file".
"""

from __future__ import annotations

from typing import Tuple

_KINDS: Tuple[Tuple[str, str], ...] = (
    ("pdf", "PDF"), ("wordprocessingml", "Word document"), ("msword", "Word document"),
    ("opendocument.text", "Word document"), ("rtf", "Word document"),
    ("spreadsheetml", "spreadsheet"), ("ms-excel", "spreadsheet"), ("csv", "spreadsheet"),
    ("presentationml", "slides"), ("ms-powerpoint", "slides"), ("json", "JSON"), ("markdown", "text"),
    ("text/", "text"), ("image/", "image"), ("video/", "video"), ("audio/", "audio"),
)

#: The kinds core.artifact_list filters by.
LISTABLE_KINDS: Tuple[str, ...] = ("PDF", "Word document", "spreadsheet", "slides", "text", "JSON", "image",
                                   "video", "audio")


#: Content types besides ``text/*`` whose bytes are their text.
_TEXT_CONTENT_TYPES = frozenset({"application/json", "application/ld+json", "application/xml",
                                 "application/javascript", "application/x-ndjson", "application/x-yaml",
                                 "application/yaml"})


def is_text_content_type(content_type: str) -> bool:
    """Whether a payload of this content type is readable text as it is."""
    base = (content_type or "").split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in _TEXT_CONTENT_TYPES


def file_kind(content_type: str) -> str:
    """The file's kind as a person would say it."""
    lowered = (content_type or "").lower()
    for marker, label in _KINDS:
        if marker in lowered:
            return label
    return lowered or "file"

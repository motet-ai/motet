"""
Motet - Developer Docs Corpus Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Product-owned developer onboarding corpus used by the HTTP
    ``/api/v1/developer-docs`` API and the agent tool ``core.docs_read``.
    Both see every page: the HTTP list is grouped by the nav
    taxonomy, and the tool reads one window at a time with reading hints
    for the pages that have them. Search is by meaning for an agent on a
    worker (``search_on_worker``: the question's embedding against one
    vector per section) and by words for the HTTP route (``search_docs``).

Usage:
    from motet.core.developer_docs import (
        list_all_docs,
        group_docs,
        search_docs,
        search_on_worker,
        read_doc_text,
        read_agent_facing,
        DOC_HINTS,
    )
"""

from .hints import DOC_HINTS, DocHint, get_doc_hint
from .corpus import (
    SAFE_DOC_PATTERN,
    DeveloperDocsError,
    DocMeta,
    DocNotFound,
    DocsDirUnavailable,
    ImageNotFound,
    InvalidDocId,
    SectionNotFound,
    get_docs_dir,
    is_safe_doc_id,
    list_agent_facing,
    list_all_docs,
    read_agent_facing,
    read_doc_image,
    read_doc_text,
)
from .search import DocsSearch, SearchHit, search, search_docs, search_on_worker
from .taxonomy import (
    NAV_ENTRIES,
    NAV_SECTIONS,
    OTHER_SECTION,
    NavGroup,
    NavSection,
    group_docs,
    nav_doc_ids,
    nav_section_id,
)

__all__ = [
    "DOC_HINTS",
    "DocHint",
    "SAFE_DOC_PATTERN",
    "DeveloperDocsError",
    "DocMeta",
    "DocNotFound",
    "DocsDirUnavailable",
    "ImageNotFound",
    "InvalidDocId",
    "SectionNotFound",
    "get_doc_hint",
    "get_docs_dir",
    "group_docs",
    "is_safe_doc_id",
    "list_agent_facing",
    "list_all_docs",
    "nav_doc_ids",
    "nav_section_id",
    "read_agent_facing",
    "read_doc_image",
    "read_doc_text",
    "search",
    "search_docs",
    "search_on_worker",
    "DocsSearch",
    "SearchHit",
    "NAV_ENTRIES",
    "NAV_SECTIONS",
    "OTHER_SECTION",
    "NavGroup",
    "NavSection",
]

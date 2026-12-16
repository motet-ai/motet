"""
Motet - Developer Docs Reading Hints

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Reading hints for pages of the developer onboarding corpus that an
    agent reaches through ``core.docs_read``: a one-line summary and the
    headings worth slicing first. Every page is readable; a hint
    only tells the agent where to start on the pages that need it (the
    workflow authoring pair the workflow builder points at).

Dependencies:
    - dataclasses: Frozen hint records

Usage:
    from motet.core.developer_docs.hints import DOC_HINTS, get_doc_hint

    hint = get_doc_hint("workflow-system")
    if hint:
        print(hint.summary, hint.suggested_sections)

Notes:
    - Suggested sections must match headings in the markdown files (see
      ``corpus._heading_matches``); a test holds them to the repo corpus.
    - Add a hint when an agent keeps reading the wrong part of a page, not
      for every page.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class DocHint:
    """Where to start on one page: a summary and the headings to slice first."""

    id: str
    summary: str
    suggested_sections: Tuple[str, ...] = ()


DOC_HINTS: Tuple[DocHint, ...] = (
    DocHint(
        id="workflow-system",
        summary=(
            "Workflow model, bundle YAML contract, placeholders / dependencies, "
            "and runtime user.* register path used by core.workflow_builder."
        ),
        suggested_sections=(
            "YAML structure",
            "Runtime-authored workflows (`user.*`)",
        ),
    ),
    DocHint(
        id="building-workflows",
        summary=("Workflow authoring tutorial and runtime register via API, CLI, " "or core.workflow_builder."),
        suggested_sections=("Runtime register via API or CLI",),
    ),
)


def get_doc_hint(doc_id: str) -> Optional[DocHint]:
    """Return the hint for ``doc_id``, or None when the page has none."""
    for hint in DOC_HINTS:
        if hint.id == doc_id:
            return hint
    return None


__all__ = ["DOC_HINTS", "DocHint", "get_doc_hint"]

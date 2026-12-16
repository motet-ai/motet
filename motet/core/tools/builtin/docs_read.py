"""
Motet - Developer Docs Read Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Built-in tool ``core.docs_read`` that lets an agent list, search and
    read Motet's documentation (the same pages as
    ``GET /api/v1/developer-docs``): what Motet is, building and deploying
    a bundle, the SDK, the CLI and the API, Chat Explorer and Manage,
    running an organization, connecting a device, security, running Motet
    yourself and how the runtime works. Reads are windowed so long
    pages do not fill the context. Product docs are not tenant artifacts.

Dependencies:
    - pydantic: Parameter schema
    - motet.core.developer_docs: Corpus, search and reading hints
    - motet.core.tools.protocol: ok/err envelopes
    - motet.core.tools.registry: ToolRegistry

Usage:
    core.docs_read()                                   # the catalog by section
    core.docs_read(query="how do I invite a teammate")   # the pages that answer it
    core.docs_read(doc_id="memory-management", section="Memory layers")
    core.docs_read(doc_id="building-workflows", offset_chars=12000)

Notes:
    - Omit doc_id and query to list the catalog: every page with
      its section, and a summary plus suggested headings for pages that
      have reading hints.
    - query takes a question or a few words and returns the pages that
      answer it, best first, each with the heading to pass as section. The
      search ranks by meaning (the question's embedding against one vector
      per section, from the worker's embedding service and its tenant's docs
      index) and lifts pages that hold a term written as code. ``ranked_by``
      in the result says ``meaning`` or ``words``: it is ``words`` while the
      worker holds no docs index or the embedding service does not answer.
    - ``core.help`` names the pages that match a how-to question and this
      tool to read them, so an agent that starts there still reaches the docs.
    - A windowed read (motet.core.tools.windowing): ``text`` is what the loop
      shows the model, a title line and the window, plus a footer naming the
      next offset_chars when the doc goes on. A window is at most one
      head-clip budget and is delivered whole, never offloaded.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from ...developer_docs.corpus import (
    DocNotFound,
    DocsDirUnavailable,
    InvalidDocId,
    SectionNotFound,
    read_agent_facing,
)
from ...developer_docs.search import search_on_worker
from ..protocol import err, ok
from ..registry import ToolRegistry
from ..windowing import WINDOW_MAX_CHARS, paged_observation, windowed_presentation

_DEFAULT_MAX_CHARS = 12_000
_SEARCH_LIMIT = 8


class DocsReadParams(BaseModel):
    """Which document to read and which window of it, or what to search for."""

    doc_id: Optional[str] = Field(
        default=None,
        description=(
            "Onboarding doc id (filename without .md), for example "
            "'memory-management' or 'workflow-system'. Omit it, and "
            "query, to list the catalog."
        ),
    )
    query: Optional[str] = Field(
        default=None,
        description=(
            "A question or a few words to find a page by, for example 'how do I "
            "invite a teammate' or 'monthly_limit'. The question's own words are "
            "enough: pages are found by meaning, and a setting, command or tool "
            "name is found as written. Returns the pages that answer it with the "
            "heading to read first. Ignored when doc_id is given."
        ),
    )
    section: Optional[str] = Field(
        default=None,
        description=(
            "Optional heading to slice (exact title, slug, or substring), "
            "for example 'YAML structure' or 'Memory layers'."
        ),
    )
    offset_chars: int = Field(
        default=0,
        ge=0,
        description="Character offset into the selected page or section.",
    )
    max_chars: Optional[int] = Field(
        default=None,
        ge=1,
        le=WINDOW_MAX_CHARS,
        description=(
            f"Maximum characters to return in this window: 1 to {WINDOW_MAX_CHARS}, "
            f"default {_DEFAULT_MAX_CHARS}. Page with offset_chars for longer docs."
        ),
    )


def _search(query: str) -> Dict[str, Any]:
    found = search_on_worker(query, limit=_SEARCH_LIMIT)
    hits = found.hits
    return {
        "mode": "search",
        "query": query,
        "ranked_by": found.ranked_by,
        "items": [
            {
                "id": hit.id,
                "title": hit.title,
                "section": hit.section,
                "heading": hit.heading,
                "snippet": hit.snippet,
                "score": hit.score,
            }
            for hit in hits
        ],
        "hint": (
            "Pass doc_id (and the heading as section) to read a page."
            if hits
            else "No page answers that; try other words, or omit query to list the catalog."
        ),
    }


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """List, search or read the developer onboarding docs."""
    try:
        parsed = DocsReadParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")

    try:
        if not parsed.doc_id and parsed.query:
            return ok(_search(parsed.query))
        payload = read_agent_facing(
            doc_id=parsed.doc_id,
            section=parsed.section,
            offset_chars=parsed.offset_chars,
            max_chars=parsed.max_chars,
        )
    except InvalidDocId as exc:
        return err(str(exc))
    except DocNotFound as exc:
        return err(str(exc))
    except DocsDirUnavailable as exc:
        return err(str(exc))
    except SectionNotFound as exc:
        available = "; ".join(exc.available) if exc.available else "(no headings)"
        return err(
            f"{exc}. Available headings: {available}",
            meta={"doc_id": exc.doc_id, "available_sections": list(exc.available)},
        )
    except Exception as exc:
        return err(f"docs_read failed: {exc}")

    if payload.get("mode") != "read":
        return ok(payload)
    # The window travels once, as the observation the loop shows the model.
    window = {key: payload.pop(key) for key in ("text", "offset_chars", "returned_chars", "total_chars", "truncated", "next_offset_chars")}
    payload.pop("hint", None)
    payload.update({key: value for key, value in window.items() if key != "text"})
    heading = f"{payload.get('title') or payload.get('doc_id')} ({payload.get('doc_id')})"
    if payload.get("section"):
        heading = f"{heading} § {payload['section']}"
    envelope = ok(payload)
    envelope["text"] = f"{heading}\n\n{paged_observation('docs_read', window)}"
    return envelope


def register(registry: ToolRegistry) -> None:
    """Register core.docs_read."""
    registry.register(
        name="core.docs_read",
        description=(
            "Read Motet's documentation: what Motet is, how to build and deploy a "
            "bundle (agents, skills, tools, workflows, the SDK, the CLI, the API), how "
            "to use Chat Explorer and Manage, how to run an organization (people and "
            "roles, model keys, spend and budgets, tool policy and approvals, privacy), "
            "how to connect a device, security and isolation, running Motet yourself, "
            "and how the runtime works (commands, agent loop, workers, memory, MCP, "
            "scheduling). Use it when a question is about Motet itself: how to do "
            "something in it, what a page or setting does, or how to write code for it; "
            "and when core.workflow_builder "
            "validation fails (workflow-system has the YAML contract). Omit doc_id "
            "and pass query (a question or a few words) to find pages, omit both to list the catalog, or "
            "pass doc_id and an optional section heading to read; use offset_chars and "
            "max_chars to page. Returns the catalog, the matching pages, or one window "
            "of a page's text with a footer naming the next offset. Do not use it for "
            "tenant files (core.artifact_read) or for the web."
        ),
        func=run,
        tool_schema=DocsReadParams,
        triggers=["docs_read:"],
        category="system",
        presentation={**windowed_presentation(), "activity": "Reading the Motet docs"},
        default_timeout_seconds=15.0,
        suggested_max_calls=4,
        cost_class="low",
        keywords=[
            "docs",
            "documentation",
            "guide",
            "manual",
            "onboarding",
            "how does motet",
            "how do i",
            "how to",
            "what is motet",
            "manage",
            "chat explorer",
            "organization admin",
            "people and roles",
            "model keys",
            "budget",
            "tool policy",
            "approvals",
            "privacy",
            "connect a device",
            "security",
            "isolation",
            "self-host",
            "motet sdk",
            "motet cli",
            "motet api",
            "bundle",
            "workflow yaml",
            "workflow_builder",
            "authoring",
            "placeholders",
            "required_inputs",
        ],
    )


__all__ = ["DocsReadParams", "register", "run"]

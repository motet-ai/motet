"""
Motet - Developer Docs Nav Taxonomy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Exclusive nav grouping for the human developer-docs surface. Filename
    stems are the ids; this map is the reading order and the left-rail
    sections in the ops dashboard and on docs.motet.dev. Each page appears
    in exactly one section. Unmapped files fall through to Other so new
    pages are visible before they are filed.

Dependencies:
    - dataclasses: Frozen section and group records
    - motet.core.developer_docs.corpus.DocMeta: Filesystem list entries

Usage:
    from motet.core.developer_docs.taxonomy import group_docs, NAV_SECTIONS

    groups = group_docs(list_all_docs())
    for group in groups:
        print(group.section_title, [item.id for item in group.items])

Notes:
    - Home is the docs landing page (``home``). The dashboard rail heading
      is that entry; it is not a collapse group.
    - Understand holds the ideas every reader needs. Build agents is the
      agent builder's path, in reading order, and Guides for builders is
      what that path links to. Add agents to your app is
      the application developer's path and Run your organization the IT
      administrator's, each in reading order. Reference is one shared
      set that the paths link into. How it works holds the runtime's internals
      and the contributor pages. The onboarding README uses the same
      sections in the same order (a unit test holds them together).
    - Page ids are filename stems. A page keeps its id when it moves to
      another section.
    - Do not import this module from corpus.py (filesystem listing stays
      independent of nav order).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from .corpus import DocMeta


@dataclass(frozen=True)
class NavSection:
    """One exclusive docs-rail group."""

    id: str
    title: str


@dataclass(frozen=True)
class NavGroup:
    """A nav section plus the corpus entries that belong in it, in rail order."""

    section_id: str
    section_title: str
    items: Tuple[DocMeta, ...]


NAV_SECTIONS: Tuple[NavSection, ...] = (
    NavSection("home", "Home"),
    NavSection("understand", "Understand"),
    NavSection("build", "Build agents"),
    NavSection("build-guides", "Guides for builders"),
    NavSection("app", "Add agents to your app"),
    NavSection("administer", "Run your organization"),
    NavSection("trust", "Security and trust"),
    NavSection("reference", "Reference"),
    NavSection("self-host", "Run it yourself"),
    NavSection("how-it-works", "How it works"),
)

OTHER_SECTION = NavSection("other", "Other")

# (doc_id, section_id) in display order within each section.
NAV_ENTRIES: Tuple[Tuple[str, str], ...] = (
    ("home", "home"),
    ("what-motet-is", "understand"),
    ("why-motet", "understand"),
    ("what-motet-decides-for-you", "understand"),
    ("what-an-agent-has", "understand"),
    ("how-a-turn-works", "understand"),
    ("how-organizations-are-kept-apart", "understand"),
    ("build-agents", "build"),
    ("get-started", "build"),
    ("build-your-first-agent", "build"),
    ("connect-your-systems", "build"),
    ("from-your-machine-to-production", "build"),
    ("see-what-it-did", "build"),
    ("put-it-in-front-of-people", "build"),
    ("your-first-bundle", "build-guides"),
    ("building-your-first-command", "build-guides"),
    ("write-a-tool", "build-guides"),
    ("how-an-agent-finds-a-tool", "build-guides"),
    ("tool-ecosystem", "build-guides"),
    ("write-a-skill", "build-guides"),
    ("when-a-servers-tools-change", "build-guides"),
    ("mcp-oauth-credentials", "build-guides"),
    ("workflow-system", "build-guides"),
    ("building-workflows", "build-guides"),
    ("when-a-workflow-pauses", "build-guides"),
    ("scheduled-commands", "build-guides"),
    ("memory-management", "build-guides"),
    ("artifacts-and-multimodal-context", "build-guides"),
    ("workspaces", "build-guides"),
    ("connect-your-machine-as-a-device", "build-guides"),
    ("advanced-concepts", "build-guides"),
    ("reasoning", "build-guides"),
    ("command-composition-patterns", "build-guides"),
    ("testing-strategies", "build-guides"),
    ("bundle-scoping-and-visibility", "build-guides"),
    ("example-bundles", "build-guides"),
    ("common-patterns", "build-guides"),
    ("best-practices", "build-guides"),
    ("identity-and-authorization", "build-guides"),
    ("observability-debugging", "build-guides"),
    ("agents-in-your-app", "app"),
    ("add-an-agent-to-your-app", "app"),
    ("conversations-agents-and-asks", "app"),
    ("draw-a-turn", "app"),
    ("errors-and-retries", "app"),
    ("each-users-data", "app"),
    ("openai-compatible-endpoint", "app"),
    ("run-your-organization", "administer"),
    ("tour-of-manage", "administer"),
    ("people-and-roles", "administer"),
    ("model-keys", "administer"),
    ("model-endpoints", "administer"),
    ("integrations-and-packages", "administer"),
    ("add-an-mcp-server", "administer"),
    ("tool-policy-and-approvals", "administer"),
    ("what-agents-did", "administer"),
    ("spend-and-budgets", "administer"),
    ("your-peoples-data", "administer"),
    ("cases-and-support-requests", "administer"),
    ("credentials", "administer"),
    ("when-something-goes-wrong", "administer"),
    ("security-and-trust", "trust"),
    ("api-reference", "reference"),
    ("admin-api-reference", "reference"),
    ("mcp-servers-reference", "reference"),
    ("schedules-reference", "reference"),
    ("authentication", "reference"),
    ("organizations-and-projects", "reference"),
    ("streaming-responses", "reference"),
    ("chat-stream-reference", "reference"),
    ("conversations", "reference"),
    ("motet-cli-reference", "reference"),
    ("cli-for-admins", "reference"),
    ("sdk-reference", "reference"),
    ("motetcontext-at-a-glance", "reference"),
    ("workspace-tools-reference", "reference"),
    ("skills-reference", "reference"),
    ("lockbox", "reference"),
    ("sdk-permissions-and-credentials", "reference"),
    ("memory-reference", "reference"),
    ("sdk-memory-and-search", "reference"),
    ("sdk-events", "reference"),
    ("bundle-manifest-and-image", "reference"),
    ("bundle-packages-reference", "reference"),
    ("artifacts-reference", "reference"),
    ("agents-reference", "reference"),
    ("concurrency-primitives", "reference"),
    ("typescript-bundles", "reference"),
    ("supported-models", "reference"),
    ("chat-explorer", "reference"),
    ("chat-explorer-code", "reference"),
    ("run-it-yourself", "self-host"),
    ("quick-start-guide", "self-host"),
    ("local-development-setup", "self-host"),
    ("configuration-reference", "self-host"),
    ("secure-your-stack", "self-host"),
    ("set-up-sign-in-services", "self-host"),
    ("mcp-integration", "self-host"),
    ("troubleshooting-guide", "self-host"),
    ("operating-system-for-ai-agents", "how-it-works"),
    ("core-concepts-overview", "how-it-works"),
    ("distributed-command-system", "how-it-works"),
    ("agent-loop", "how-it-works"),
    ("isolation-and-encryption", "how-it-works"),
    ("worker-system-routing", "how-it-works"),
    ("worker-targeting-guide", "how-it-works"),
    ("how-an-mcp-server-runs", "how-it-works"),
    ("canonical-llm-protocol", "how-it-works"),
    ("device-link", "how-it-works"),
    ("project-structure", "how-it-works"),
    ("contributing-guide", "how-it-works"),
    ("extending-the-cli", "how-it-works"),
)


def _validate_nav() -> None:
    seen: set[str] = set()
    section_ids = {section.id for section in NAV_SECTIONS}
    for doc_id, section_id in NAV_ENTRIES:
        if doc_id in seen:
            raise ValueError(f"Duplicate nav entry: {doc_id}")
        if section_id not in section_ids:
            raise ValueError(f"Unknown section {section_id!r} for {doc_id}")
        seen.add(doc_id)


_validate_nav()


def nav_doc_ids() -> frozenset[str]:
    """Return every doc id assigned to a named section."""
    return frozenset(doc_id for doc_id, _ in NAV_ENTRIES)


def nav_section_id(doc_id: str) -> str:
    """Return the section id for ``doc_id``, or ``other`` when unmapped."""
    for mapped_id, section_id in NAV_ENTRIES:
        if mapped_id == doc_id:
            return section_id
    return OTHER_SECTION.id


def group_docs(items: Sequence[DocMeta]) -> List[NavGroup]:
    """Partition corpus entries into exclusive nav sections.

    Empty sections are omitted. Files not in ``NAV_ENTRIES`` append under
    Other, in the order ``list_all_docs`` returned them.
    """
    by_id: Dict[str, DocMeta] = {item.id: item for item in items}
    grouped: List[NavGroup] = []
    claimed: set[str] = set()

    for section in NAV_SECTIONS:
        section_items = tuple(
            by_id[doc_id]
            for doc_id, section_id in NAV_ENTRIES
            if section_id == section.id and doc_id in by_id
        )
        if not section_items:
            continue
        claimed.update(item.id for item in section_items)
        grouped.append(
            NavGroup(
                section_id=section.id,
                section_title=section.title,
                items=section_items,
            )
        )

    leftover = tuple(item for item in items if item.id not in claimed)
    if leftover:
        grouped.append(
            NavGroup(
                section_id=OTHER_SECTION.id,
                section_title=OTHER_SECTION.title,
                items=leftover,
            )
        )
    return grouped


__all__ = [
    "NAV_ENTRIES",
    "NAV_SECTIONS",
    "OTHER_SECTION",
    "NavGroup",
    "NavSection",
    "group_docs",
    "nav_doc_ids",
    "nav_section_id",
]

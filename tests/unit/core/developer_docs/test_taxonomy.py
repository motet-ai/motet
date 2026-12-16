"""
Motet - Developer Docs Nav Taxonomy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Unit tests for the exclusive onboarding nav taxonomy: section
    membership, display order, Other fallback, drift against the real
    docs/developer_onboarding tree, and the onboarding README's index
    listing the same sections and pages in the same order.

Dependencies:
    - pytest
    - motet.core.developer_docs

Usage:
    pytest tests/unit/core/developer_docs/test_taxonomy.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from motet.core.developer_docs.corpus import DocMeta, get_docs_dir, list_all_docs
from motet.core.developer_docs.taxonomy import (
    NAV_ENTRIES,
    NAV_SECTIONS,
    OTHER_SECTION,
    group_docs,
    nav_doc_ids,
    nav_section_id,
)


def _meta(doc_id: str) -> DocMeta:
    return DocMeta(
        id=doc_id,
        filename=f"{doc_id}.md",
        title=doc_id,
        path=Path(f"{doc_id}.md"),
    )


def test_group_docs_uses_taxonomy_order_and_omits_empty_sections() -> None:
    groups = group_docs(
        [
            _meta("workflow-system"),
            _meta("home"),
            _meta("building-workflows"),
            _meta("quick-start-guide"),
        ]
    )
    assert [group.section_id for group in groups] == ["home", "build-guides", "self-host"]
    assert [item.id for item in groups[0].items] == ["home"]
    assert [item.id for item in groups[1].items] == ["workflow-system", "building-workflows"]
    assert [item.id for item in groups[2].items] == ["quick-start-guide"]


def test_group_docs_puts_unmapped_files_in_other() -> None:
    groups = group_docs([_meta("99-brand-new-page"), _meta("quick-start-guide")])
    assert groups[0].section_id == "self-host"
    assert groups[-1].section_id == OTHER_SECTION.id
    assert [item.id for item in groups[-1].items] == ["99-brand-new-page"]


def test_nav_section_id_known_and_unknown() -> None:
    assert nav_section_id("home") == "home"
    assert nav_section_id("build-your-first-agent") == "build"
    assert nav_section_id("scheduled-commands") == "build-guides"
    assert nav_section_id("chat-explorer") == "reference"
    assert nav_section_id("draw-a-turn") == "app"
    assert nav_section_id("local-development-setup") == "self-host"
    assert nav_section_id("99-missing") == OTHER_SECTION.id


def test_http_list_returns_sections_in_taxonomy_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "home.md").write_text("# Landing\n", encoding="utf-8")
    (tmp_path / "quick-start-guide.md").write_text("# Quick Start\n", encoding="utf-8")
    (tmp_path / "workflow-system.md").write_text("# Workflows\n", encoding="utf-8")
    monkeypatch.setenv("MOTET_DEVELOPER_DOCS_DIR", str(tmp_path))

    from motet.interfaces.api.v1.developer_docs import list_docs

    listed = list_docs()
    from motet._version import get_version

    assert listed.version == get_version()
    assert [item.id for item in listed.items] == [
        "home",
        "workflow-system",
        "quick-start-guide",
    ]
    assert [section.id for section in listed.sections] == ["home", "build-guides", "self-host"]
    assert listed.items[0].section == "home"
    assert listed.sections[0].title == "Home"


def test_taxonomy_covers_repo_corpus() -> None:
    """Every onboarding page has exactly one nav section."""
    docs_dir = get_docs_dir()
    if docs_dir is None:
        pytest.skip("developer onboarding docs dir not present")
    listed = {item.id for item in list_all_docs()}
    mapped = nav_doc_ids()
    assert listed == mapped, (
        f"unmapped={sorted(listed - mapped)} missing_on_disk={sorted(mapped - listed)}"
    )
    assert [section.id for section in NAV_SECTIONS] == [
        "home",
        "understand",
        "build",
        "build-guides",
        "app",
        "administer",
        "trust",
        "reference",
        "self-host",
        "how-it-works",
    ]


def test_the_onboarding_readme_lists_the_same_sections_and_pages() -> None:
    """The README index and the docs rail (and docs.motet.dev) are one reading order."""
    import re

    docs_dir = get_docs_dir()
    if docs_dir is None:
        pytest.skip("developer onboarding docs dir not present")
    text = (docs_dir / "README.md").read_text(encoding="utf-8")
    index = text[text.index("## Understand"):text.index("## Find it by topic")]
    listed = []
    for block in re.split(r"^## ", index, flags=re.M)[1:]:
        title, _, body = block.partition("\n")
        pages = [m.group(1) for line in body.splitlines() if re.match(r"\s*(?:-|\d+\.)\s", line)
                 for m in [re.search(r"\]\(\./([a-z0-9][^)#]*)\.md", line)] if m]
        listed.append((title.strip(), pages))
    expected = [
        (section.title, [doc_id for doc_id, section_id in NAV_ENTRIES if section_id == section.id])
        for section in NAV_SECTIONS
        if section.id != "home"
    ]
    assert listed == expected

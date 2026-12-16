"""
Motet - Developer Docs Sections and Word Ranking Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Unit tests for the two things the docs search is built on: the corpus
    cut into plain-text sections (``sections.py``) and the ranking of pages
    by the words they share with a question (``lexical.py``).

Dependencies:
    - pytest
    - motet.core.developer_docs.sections, motet.core.developer_docs.lexical

Usage:
    pytest tests/unit/core/developer_docs/test_sections_and_lexical.py -q

Notes:
    - Each test writes its own pages under ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from motet.core.developer_docs.lexical import exact_terms, query_terms, rank_pages, stem
from motet.core.developer_docs.sections import corpus_sections, page_sections

pytestmark = pytest.mark.unit


@pytest.fixture
def docs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "people-and-roles.md").write_text(
        "# People and roles\n\nWho is in your organization.\n\n"
        "## Invite someone\n\nInvite people by email. They get a **link** to [join](x.md).\n\n"
        "### Roles\n\n| Role | May |\n|---|---|\n| admin | everything |\n\n"
        "#### A deeper heading\n\nStays inside Roles.\n",
        encoding="utf-8",
    )
    (tmp_path / "spend-and-budgets.md").write_text(
        "# Spend and budgets\n\n## Set limits\n\nSet a daily and a monthly limit. Spending past it stops turns.\n\n"
        "```bash\nmotet budget set --monthly_limit 50\n```\n",
        encoding="utf-8",
    )
    (tmp_path / "configuration-reference.md").write_text(
        "# Configuration reference\n\n## Settings\n\nMOTET_LIMIT sets a limit. limit limit limit limit limit.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MOTET_DEVELOPER_DOCS_DIR", str(tmp_path))
    return tmp_path


def test_a_page_is_cut_at_its_second_and_third_level_headings(docs_dir: Path) -> None:
    sections = [s for s in corpus_sections().sections if s.doc_id == "people-and-roles"]
    assert [s.heading for s in sections] == [None, "Invite someone", "Roles"]
    assert sections[0].text == "People and roles Who is in your organization."
    assert "A deeper heading Stays inside Roles." in sections[2].text


def test_section_text_is_plain(docs_dir: Path) -> None:
    invite = next(s for s in corpus_sections().sections if s.heading == "Invite someone")
    assert invite.text == "Invite someone Invite people by email. They get a link to join."
    roles = next(s for s in corpus_sections().sections if s.heading == "Roles")
    assert "|" not in roles.text and "---" not in roles.text and "admin everything" in roles.text
    budget = next(s for s in corpus_sections().sections if s.heading == "Set limits")
    assert "motet budget set --monthly_limit 50" in budget.text and "```" not in budget.text


def test_the_embedded_text_names_the_page_and_the_heading() -> None:
    lead, section = page_sections("p", "The page", "# The page\n\nLead.\n\n## A `coded` heading\n\nBody.\n")
    assert lead.embed_text.startswith("The page\n") and section.heading == "A coded heading"
    assert section.embed_text.startswith("The page: A coded heading\n")


def test_the_digest_changes_with_a_pages_text(docs_dir: Path) -> None:
    before = corpus_sections().digest
    assert corpus_sections().digest == before
    (docs_dir / "spend-and-budgets.md").write_text("# Spend and budgets\n\n## Set limits\n\nOther words.\n",
                                                    encoding="utf-8")
    assert corpus_sections().digest != before


@pytest.mark.parametrize("word, expected", [
    ("spending", "spend"), ("spends", "spend"), ("limits", "limit"), ("stopped", "stop"), ("policies", "policy"),
    ("invite", "invit"), ("inviting", "invit"), ("access", "access"), ("status", "status"), ("api", "api"),
])
def test_stems(word: str, expected: str) -> None:
    assert stem(word) == expected


def test_a_questions_small_words_are_not_searched() -> None:
    assert query_terms("How do I set a spending limit?") == ["set", "spend", "limit"]
    assert query_terms("to a") == ["to", "a"]
    assert exact_terms("what does monthly_limit do with core.spawn_agents") == ["monthly_limit", "core.spawn_agents"]
    assert exact_terms("set a spending limit") == []


def test_a_word_in_the_title_outranks_the_same_word_repeated_in_a_body(docs_dir: Path) -> None:
    ranked = rank_pages("budgets limit")
    assert [page.doc_id for page in ranked][:2] == ["spend-and-budgets", "configuration-reference"]
    assert ranked[0].heading == "Set limits" and ranked[0].coverage == 1.0
    assert ranked[1].coverage == 0.5


def test_a_page_need_not_hold_every_word_and_stems_match(docs_dir: Path) -> None:
    ranked = rank_pages("inviting a teammate")
    assert [page.doc_id for page in ranked] == ["people-and-roles"]
    assert ranked[0].heading == "Invite someone" and ranked[0].coverage == 0.5


def test_a_term_written_as_code_puts_the_page_that_holds_it_first(docs_dir: Path) -> None:
    assert rank_pages("monthly_limit")[0].doc_id == "spend-and-budgets"
    assert rank_pages("zebra quartz") == []

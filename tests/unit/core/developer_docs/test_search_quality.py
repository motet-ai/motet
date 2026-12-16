"""
Motet - Developer Docs Search Quality Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Holds the documentation search to the question set in
    ``docs_questions.json``: questions people ask in their own words, by
    reader, each with the pages that answer it. A question is found when one
    of its pages is in the first three results.

    The unit suite has no embedding service, so this scores the word ranking
    (what ``GET /api/v1/developer-docs/search`` uses and what an agent's
    search falls back to). The search by meaning is scored against the same
    set with a running embedding server.

Dependencies:
    - pytest
    - motet.core.developer_docs: the real pages under ``docs/developer_onboarding/``

Usage:
    pytest tests/unit/core/developer_docs/test_search_quality.py -q

Notes:
    - Measured 2026-12-10 on 70 questions: by words 46 found, by meaning with
      words 62 (the search this replaced, every word in the page: 25).
    - A renamed or removed page fails the first test: name its new id in the
      question set. A change to the ranking or to the pages that drops the
      word ranking under the floor fails the second.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.developer_docs import list_all_docs
from motet.core.developer_docs.search import search_docs

pytestmark = pytest.mark.unit

# The word ranking found 46 of the 70 on the day it was measured; the floor leaves room for a page's rewording.
WORDS_FLOOR = 42
# Terms written as code and short keyword searches are what the word ranking is for: all of them are found.
WORDS_MUST_FIND = ("exact term", "keywords")


@pytest.fixture(scope="module")
def questions() -> List[Dict[str, Any]]:
    return json.loads((Path(__file__).parent / "docs_questions.json").read_text(encoding="utf-8"))["questions"]


@pytest.fixture(autouse=True)
def real_docs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_DEVELOPER_DOCS_DIR", raising=False)


def test_every_question_names_pages_that_exist(questions: List[Dict[str, Any]]) -> None:
    pages = {meta.id for meta in list_all_docs()}
    assert len(questions) >= 60
    for question in questions:
        assert question["pages"], question["q"]
        missing = [page for page in question["pages"] if page not in pages]
        assert not missing, f"{question['q']!r} names pages the docs no longer have: {missing}"


def test_the_word_ranking_finds_the_questions(questions: List[Dict[str, Any]]) -> None:
    found: List[str] = []
    missed: Dict[str, List[str]] = {}
    for question in questions:
        top = [hit.id for hit in search_docs(question["q"], limit=3)]
        if any(page in question["pages"] for page in top):
            found.append(question["q"])
        else:
            missed.setdefault(question["reader"], []).append(f"{question['q']} -> {top}")
    assert len(found) >= WORDS_FLOOR, f"found {len(found)} of {len(questions)}; missed: {missed}"
    for reader in WORDS_MUST_FIND:
        assert reader not in missed, missed[reader]

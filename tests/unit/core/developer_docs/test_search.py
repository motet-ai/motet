"""
Motet - Developer Docs Search Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Unit tests for the documentation search: by words alone (what the HTTP
    ``GET /api/v1/developer-docs/search`` route does), by meaning with a docs
    index and a question's vector, and the fall back from one to the other.

Dependencies:
    - pytest
    - fastapi TestClient
    - motet.core.developer_docs.search, motet.core.developer_docs.vector_index
    - motet.interfaces.api.v1.developer_docs

Usage:
    pytest tests/unit/core/developer_docs/test_search.py
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.developer_docs.search import search, search_docs, search_on_worker
from motet.core.developer_docs.sections import corpus_sections
from motet.core.developer_docs.vector_index import DocsIndex, unit_float16


@pytest.fixture
def docs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "quick-start-guide.md").write_text(
        "# Quick Start Guide\n\nInstall Motet and run your first command.\n",
        encoding="utf-8",
    )
    (tmp_path / "worker-targeting-guide.md").write_text(
        "# Worker Targeting Guide\n\n"
        "## Targeting a worker\n\n"
        "Route a command to a specific worker pool.\n",
        encoding="utf-8",
    )
    (tmp_path / "workflow-system.md").write_text(
        "# Workflow System\n\n"
        "YAML steps can call another command. Targeting is mentioned only here.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MOTET_DEVELOPER_DOCS_DIR", str(tmp_path))
    return tmp_path


def test_short_query_returns_no_hits(docs_dir: Path) -> None:
    assert search_docs("") == []
    assert search_docs("w") == []
    assert search_docs("   ") == []


def test_the_page_that_holds_more_of_the_words_is_first(docs_dir: Path) -> None:
    hits = search_docs("worker targeting")
    assert [hit.id for hit in hits] == ["worker-targeting-guide", "workflow-system"]
    assert hits[0].score == 100 and hits[1].score < 50


def test_a_page_that_holds_under_half_of_the_words_is_not_a_hit(docs_dir: Path) -> None:
    assert search_docs("zebra quartz") == []
    assert search_docs("translate this command into French") == []
    assert [hit.id for hit in search_docs("install zebra")] == ["quick-start-guide"]


def test_title_match_ranks_above_body_only(docs_dir: Path) -> None:
    hits = search_docs("targeting")
    assert [hit.id for hit in hits] == [
        "worker-targeting-guide",
        "workflow-system",
    ]
    assert hits[0].score > hits[1].score
    assert hits[0].heading == "Targeting a worker"
    assert "worker" in hits[0].snippet.lower()


def test_search_endpoint_is_not_captured_as_doc_id(docs_dir: Path) -> None:
    from motet.interfaces.api.v1.developer_docs import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    response = client.get(
        "/api/v1/developer-docs/search",
        params={"q": "quick start"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["query"] == "quick start"
    assert [item["id"] for item in payload["items"]] == ["quick-start-guide"]
    assert payload["items"][0]["section"] == "self-host"
    assert payload["items"][0]["section_title"] == "Run it yourself"


def test_a_question_finds_what_its_keywords_find(docs_dir: Path) -> None:
    keywords = [hit.id for hit in search_docs("worker targeting")]
    question = [hit.id for hit in search_docs("how do I do worker targeting?")]
    assert question == keywords
    assert question[0] == "worker-targeting-guide"
    # The title holds every counted word, so it still ranks as a title match.
    assert search_docs("what is the worker targeting guide")[0].score == 100


def test_a_query_of_small_words_only_is_searched_as_written(docs_dir: Path) -> None:
    assert [hit.id for hit in search_docs("to a")] == ["worker-targeting-guide"]


def test_snippet_is_plain_text(docs_dir: Path) -> None:
    (docs_dir / "spend-and-budgets.md").write_text(
        "# Spend and budgets\n\n"
        "<!-- private-only -->\n"
        "| Setting | Meaning |\n|---|---|\n"
        "| `monthly_limit` | The **budget** for a [project](organizations-and-projects.md#projects) |\n"
        "\n```bash\nmotet budgets set\n```\n",
        encoding="utf-8",
    )
    snippet = search_docs("monthly_limit")[0].snippet
    assert "monthly_limit The budget for a project" in snippet
    for mark in ("`", "**", "|", "](", "<!--", "---"):
        assert mark not in snippet


def test_heading_of_a_hit_is_plain_text(docs_dir: Path) -> None:
    (docs_dir / "chat-stream-reference.md").write_text(
        "# Chat stream reference\n\n### `seat_budget_full`\n\nThe seat budget is used up.\n",
        encoding="utf-8",
    )
    assert search_docs("seat_budget_full")[0].heading == "seat_budget_full"


DIM = 4
# One direction per subject: the stand-in for an embedding model.
_SUBJECTS = {"install": 0, "route": 1, "yaml": 2, "budget": 3}


def _vector(*subjects: str) -> List[float]:
    vector = [0.05] * DIM
    for subject in subjects:
        vector[_SUBJECTS[subject]] = 1.0
    return vector


def _index(docs_dir: Path) -> DocsIndex:
    subject = {"quick-start-guide": "install", "worker-targeting-guide": "route", "workflow-system": "yaml"}
    sections = corpus_sections().sections
    return DocsIndex("v1", "model", DIM, [(section.doc_id, section.heading) for section in sections],
                     b"".join(unit_float16(_vector(subject[section.doc_id]), DIM) for section in sections))


def test_by_meaning_a_question_finds_a_page_it_shares_no_words_with(docs_dir: Path) -> None:
    question = "where do I send a job to one machine"
    assert search_docs(question) == []
    found = search(question, embed_query=lambda _text: _vector("route"), index=_index(docs_dir))
    assert found.ranked_by == "meaning"
    assert found.hits[0].id == "worker-targeting-guide" and found.hits[0].score >= 95
    assert found.hits[0].snippet.startswith("Worker Targeting Guide") or found.hits[0].heading == "Targeting a worker"
    # The other pages are far from the question and are not hits.
    assert [hit.id for hit in found.hits] == ["worker-targeting-guide"]


def test_by_meaning_a_term_written_as_code_puts_the_page_that_holds_it_first(docs_dir: Path) -> None:
    (docs_dir / "spend-and-budgets.md").write_text("# Spend and budgets\n\n## Limits\n\nSet `monthly_limit`.\n",
                                                    encoding="utf-8")
    index = _index_with(docs_dir, {"spend-and-budgets": _vector("budget")})
    # Nearer the workflow page (0.78) than the budgets page (0.71).
    nearer_another_page = [0.05, 0.05, 1.0, 0.9]
    found = search("monthly_limit", embed_query=lambda _text: nearer_another_page, index=index)
    assert found.ranked_by == "meaning"
    assert [hit.id for hit in found.hits] == ["spend-and-budgets", "workflow-system"]
    assert found.hits[0].heading == "Limits" and "monthly_limit" in found.hits[0].snippet
    # Without a term written as code the word ranking only nudges: the nearer page stays first.
    plain = search("the limits", embed_query=lambda _text: nearer_another_page, index=index)
    assert [hit.id for hit in plain.hits] == ["workflow-system", "spend-and-budgets"]


def _index_with(docs_dir: Path, vectors: Any) -> DocsIndex:
    subject = {"quick-start-guide": "install", "worker-targeting-guide": "route", "workflow-system": "yaml"}
    sections = corpus_sections().sections
    return DocsIndex("v1", "model", DIM, [(section.doc_id, section.heading) for section in sections], b"".join(
        unit_float16(vectors.get(section.doc_id) or _vector(subject[section.doc_id]), DIM) for section in sections))


def test_a_question_about_something_else_falls_back_to_words(docs_dir: Path) -> None:
    far = [1.0, -1.0, 1.0, -1.0]
    found = search("worker targeting", embed_query=lambda _text: far, index=_index(docs_dir))
    assert found.ranked_by == "words" and found.hits[0].id == "worker-targeting-guide"
    nothing = search("zebra quartz", embed_query=lambda _text: far, index=_index(docs_dir))
    assert nothing.hits == [] and nothing.ranked_by == "words"
    # A page that holds only some of the question's words is not an answer when no section is near it:
    # by words alone it would be a hit.
    assert [hit.id for hit in search_docs("worker zebra")] == ["worker-targeting-guide"]
    assert search("worker zebra", embed_query=lambda _text: far, index=_index(docs_dir)).hits == []


def test_an_index_of_an_earlier_release_still_ranks(docs_dir: Path) -> None:
    # The tenant holds the last release's index until this release's is built: it names a page that is
    # gone and a heading that was renamed.
    rows = [("worker-targeting-guide", "Sending work to a machine"), ("a-page-that-was-removed", None)]
    index = DocsIndex("earlier", "model", DIM, rows, b"".join(unit_float16(_vector("route"), DIM) for _ in rows))
    found = search("where do I send a job to one machine", embed_query=lambda _text: _vector("route"), index=index)
    assert found.ranked_by == "meaning" and [hit.id for hit in found.hits] == ["worker-targeting-guide"]
    # A heading the page no longer has is read from the page's start.
    assert found.hits[0].heading is None


def test_an_embedding_service_that_does_not_answer_falls_back_to_words(docs_dir: Path) -> None:
    def _down(_text: str) -> List[float]:
        raise RuntimeError("embedding service unreachable")

    found = search("worker targeting", embed_query=_down, index=_index(docs_dir))
    assert found.ranked_by == "words" and found.hits[0].id == "worker-targeting-guide"


def test_a_worker_without_an_index_ranks_by_words(docs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.developer_docs.vector_index.tenant_index", lambda: None)
    found = search_on_worker("worker targeting", embed_query=lambda _text: _vector("route"))
    assert found.ranked_by == "words" and found.hits[0].id == "worker-targeting-guide"

    monkeypatch.setattr("motet.core.developer_docs.vector_index.tenant_index", lambda: _index(docs_dir))
    found = search_on_worker("where do I send a job", embed_query=lambda _text: _vector("route"))
    assert found.ranked_by == "meaning" and found.hits[0].id == "worker-targeting-guide"


def test_a_worker_whose_index_cannot_be_read_ranks_by_words(docs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _lost() -> Any:
        raise ConnectionError("valkey unreachable")

    monkeypatch.setattr("motet.core.developer_docs.vector_index.tenant_index", _lost)
    found = search_on_worker("worker targeting", embed_query=lambda _text: _vector("route"))
    assert found.ranked_by == "words" and found.hits[0].id == "worker-targeting-guide"

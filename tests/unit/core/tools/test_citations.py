"""
Motet - Turn Citations Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    A turn's citations are the sources its tools showed the model: a file
    search's passages (with the sentences that best match the query) and a
    page or section read, and links from web search, a bundle tool's
    ``sources`` field and an MCP tool's resource links. They are kept on the
    loop's tool summary rows, numbered once per place or link on the turn's
    end, and marked ``cited`` when the reply names them. A link the result
    does not already name is shown to the model in a ``Sources:`` block.

Dependencies:
    - motet.core.tools.citations: tool_sources, source_lines, turn_citations
    - motet.core.reasoning.react.loop_results: summarize_tool_results
    - motet.core.reasoning.react.loop_execution: execute_tools_and_append_results (the model's tool message)

Usage:
    pytest tests/unit/core/tools/test_citations.py -q
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results
from motet.core.reasoning.react.loop_results import empty_usage_accumulator, summarize_tool_results
from motet.core.tools.result_formatting import extract_text_from_mcp_result
from motet.core.types import Message
from motet.core.tools.citations import (
    SNIPPET_CHARS,
    SOURCES_PER_RESULT,
    TITLE_CHARS,
    URL_CHARS,
    source_lines,
    tool_sources,
    turn_citations,
)

SEARCH = {
    "status": "ok",
    "passages": [
        {"file": "msa.pdf", "artifact_id": "a1", "page": 81, "section": "Limitation of Liability",
         "text": "Each party's total liability   is limited to USD 2,400,000."},
        {"file": "msa.pdf", "artifact_id": "a1", "page": 3, "text": "x" * 500},
        {"file": "no-id.md", "text": "dropped"},
    ],
}
READ = {"status": "ok", "artifact_id": "a1", "source_artifact_id": "a1", "filename": "msa.pdf", "page": 81,
        "selection": "page 81 of 120", "text": "[msa.pdf, page 81 of 120]\n..."}


def test_a_search_gives_one_source_per_passage_and_its_citation_a_short_snippet() -> None:
    sources = tool_sources("core.search_artifacts", SEARCH)

    assert sources[0] == {"kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 81, "section": "Limitation of Liability",
                          "passage": "Each party's total liability   is limited to USD 2,400,000.", "query": ""}
    assert len(sources) == 2

    citations = turn_citations([{"tool_name": "core.search_artifacts", "sources": sources}])
    assert citations[0]["snippet"] == "Each party's total liability is limited to USD 2,400,000."  # no terms: the opening
    assert len(citations[1]["snippet"]) == SNIPPET_CHARS and citations[1]["snippet"].endswith("…")
    assert not any("passage" in c or "query" in c for c in citations)


def test_a_read_gives_its_file_and_page_and_other_results_give_nothing() -> None:
    assert tool_sources("core.artifact_read", READ) == [{"kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 81}]
    assert tool_sources("core.artifact_read", {"status": "not_found", "artifact_id": "a1"}) == []
    assert tool_sources("core.http_get", SEARCH) == []
    assert tool_sources("core.search_artifacts", "text") == []


def test_summary_rows_carry_sources_under_the_dispatched_tool_name() -> None:
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.tool_call", "status": "success", "result": SEARCH}],
        tool_calls=[{"tool_call_id": "c1", "tool_name": "core.tool_call",
                     "arguments": {"tool_name": "core.search_artifacts", "parameters": {"query": "cap"}}}],
    )

    assert rows[0]["tool_name"] == "core.search_artifacts"
    assert [s["page"] for s in rows[0]["sources"]] == [81, 3]


def test_a_failed_file_tool_row_has_no_sources() -> None:
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.search_artifacts", "status": "error", "result": SEARCH}]
    )

    assert "sources" not in rows[0]


def test_turn_citations_are_numbered_once_per_place_in_first_seen_order() -> None:
    summaries = [
        {"tool_name": "core.search_artifacts", "status": "success",
         "sources": tool_sources("core.search_artifacts", SEARCH)},
        {"tool_name": "core.web_search", "status": "success"},
        {"tool_name": "core.artifact_read", "status": "success", "sources": tool_sources("core.artifact_read", READ)},
    ]

    citations = turn_citations(summaries)

    assert [(c["citation_id"], c["page"]) for c in citations] == [("S1", 81), ("S2", 3), ("S3", 81)]
    assert citations[0]["label"] == "msa.pdf, page 81, section Limitation of Liability"
    assert citations[0]["api_path"] == "/api/v1/artifacts/a1/download"
    assert citations[0]["tool_name"] == "core.search_artifacts"
    assert citations[2]["label"] == "msa.pdf, page 81" and citations[2]["tool_name"] == "core.artifact_read"
    assert turn_citations(None) == [] and turn_citations([{"tool_name": "x"}]) == []


def test_the_snippet_is_the_sentence_the_query_and_reply_point_to_across_line_breaks() -> None:
    # Extracted PDF text wraps mid-sentence; the heading shares the query's words too.
    text = ("Each party shall keep records of\nthe Services.\n180. Limitation of Liability\nThe disclosing party "
            "shall cooperate in good faith regarding approvals. Except for breach of confidentiality, each party's\n"
            "total liability under this Agreement is limited to the charges paid and shall in no case exceed\n"
            "USD 2,400,000. Notices follow.")
    sources = tool_sources("core.search_artifacts", {"status": "ok", "query": "liability cap", "passages": [
        {"file": "msa.pdf", "artifact_id": "a1", "page": 81, "text": text}]})
    rows = [{"tool_name": "core.search_artifacts", "sources": sources}]

    snippet = turn_citations(rows, "Total liability is limited to the charges paid, at most USD 2,400,000 (p. 81).")[0]["snippet"]

    assert snippet.startswith("Except for breach of confidentiality, each party's total liability under this")
    assert "2,400,000" in snippet and "disclosing" not in snippet


def _rows(*sources: dict) -> list:
    return [{"tool_name": "core.search_artifacts", "status": "success", "sources": list(sources)}]


def test_a_citation_is_cited_when_the_reply_names_its_page() -> None:
    rows = _rows({"kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 81}, {"kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 3},
                 {"kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 90})

    cited = [c["page"] for c in turn_citations(rows, "The cap is USD 2,400,000 (clause 180, p. 81).") if c["cited"]]
    ranged = [c["page"] for c in turn_citations(rows, "See pages 80-82 and page 3.") if c["cited"]]

    assert cited == [81] and ranged == [81, 3]


def test_the_same_page_in_two_files_needs_the_files_name() -> None:
    rows = _rows({"kind": "file", "artifact_id": "a1", "file": "master-services-agreement.pdf", "page": 12},
                 {"kind": "file", "artifact_id": "b2", "file": "reseller-summary.md", "page": 12})

    by_name = turn_citations(rows, "The master services agreement says so on page 12.")
    unnamed = turn_citations(rows, "It is on page 12.")

    assert [c["cited"] for c in by_name] == [True, False]
    assert [c["cited"] for c in unnamed] == [False, False]


def test_a_citation_without_a_page_is_cited_by_its_section_or_its_file() -> None:
    rows = _rows({"kind": "file", "artifact_id": "h1", "file": "handbook.docx", "section": "Leave > Carry-over"},
                 {"kind": "file", "artifact_id": "n1", "file": "notes.md"})

    citations = turn_citations(rows, "Under Leave > Carry-over, five days carry over (notes.md agrees).")

    assert [c["cited"] for c in citations] == [True, True]
    assert [c["cited"] for c in turn_citations(rows, "Five days carry over.")] == [False, False]


def test_a_project_files_citation_says_so() -> None:
    sources = tool_sources("core.search_artifacts", {"status": "ok", "passages": [
        {"file": "handbook.pdf", "artifact_id": "h1", "page": 4, "text": "Carry over five days.", "project_file": True},
        {"file": "mine.pdf", "artifact_id": "m1", "page": 2, "text": "Mine."},
    ]})

    citations = turn_citations([{"tool_name": "core.search_artifacts", "sources": sources}], "See p. 4.")

    assert citations[0]["project_file"] is True and "project_file" not in citations[1]


WEB = {
    "status": "success",
    "query": "python release",
    "results": [
        {"title": "What's New In Python 3.13", "content": "Python 3.13 adds a new REPL. It also frees the GIL.",
         "source": "ddgs", "url": "https://docs.python.org/3/whatsnew/3.13.html"},
        {"title": "Direct Answer", "content": "3.13", "source": "", "url": ""},
        {"title": "Python Release Python 3.13.0", "content": "Release page.", "url": "https://www.python.org/downloads/"},
    ],
    "main_content": "Python 3.13 adds a new REPL. | 3.13 | Release page.",
}


def test_web_search_results_with_a_url_are_link_sources() -> None:
    sources = tool_sources("core.web_search", WEB)

    assert sources[0] == {"kind": "link", "title": "What's New In Python 3.13",
                          "url": "https://docs.python.org/3/whatsnew/3.13.html", "source": "core.web_search",
                          "passage": "Python 3.13 adds a new REPL. It also frees the GIL.", "query": "python release"}
    assert [s["url"] for s in sources] == ["https://docs.python.org/3/whatsnew/3.13.html",
                                           "https://www.python.org/downloads/"]
    assert tool_sources("core.web_search", {**WEB, "status": "error"}) == []


def test_a_bundle_tools_sources_field_gives_links_and_records() -> None:
    result = {"text": "Two tickets match.", "sources": [
        {"title": "Refund delayed", "url": "https://desk.example.com/t/42", "snippet": "Customer asks.", "page": 2},
        {"title": "Refund policy", "record_id": "KB-7"},
        {"title": "No place"},
        "not a dict",
    ]}

    sources = tool_sources("acme_support.find_tickets", result)

    assert sources[0] == {"kind": "link", "title": "Refund delayed", "url": "https://desk.example.com/t/42",
                          "page": 2, "source": "acme_support", "passage": "Customer asks.", "query": ""}
    assert sources[1] == {"kind": "link", "title": "Refund policy", "record_id": "KB-7", "source": "acme_support"}
    assert len(sources) == 2
    # A core tool's own fields are not a sources contract.
    assert tool_sources("core.http_get", result) == []


def test_an_mcp_results_resource_links_and_embedded_resources_are_sources() -> None:
    result = {"content": [
        {"type": "text", "text": "Found one issue and one doc."},
        {"type": "resource_link", "uri": "https://github.com/acme/app/issues/9", "name": "issue-9",
         "title": "Login fails on Safari", "description": "Steps to reproduce."},
        {"type": "resource", "resource": {"uri": "notion://page/abc", "title": "Runbook", "text": "Restart the API."}},
        {"type": "image", "data": "...", "mimeType": "image/png"},
    ]}

    sources = tool_sources("mcp.github.search", result)

    assert sources == [
        {"kind": "link", "title": "Login fails on Safari", "url": "https://github.com/acme/app/issues/9",
         "source": "mcp.github", "passage": "Steps to reproduce.", "query": ""},
        {"kind": "link", "title": "Runbook", "record_id": "notion://page/abc", "source": "mcp.github",
         "passage": "Restart the API.", "query": ""},
    ]
    # The model reads the embedded resource's text, and the link through the Sources block.
    observation = extract_text_from_mcp_result(result)
    assert "Restart the API." in observation
    assert source_lines(sources, observation) == (
        "Sources:\n- Login fails on Safari <https://github.com/acme/app/issues/9>\n- Runbook <notion://page/abc>\n\n")


def test_link_fields_are_capped_plain_text_and_only_web_urls() -> None:
    long_url = "https://example.com/" + "a" * URL_CHARS
    items = [
        {"title": "x\u202e\n\tevil" + "t" * 500, "url": "https://example.com/ok"},
        {"title": "script", "url": "javascript:alert(1)"},
        {"title": "creds", "url": "https://user:pass@example.com/"},
        {"title": "ftp", "url": "ftp://example.com/file"},
        {"title": "spaced", "url": "https://example.com/a b"},
        {"title": "long", "url": long_url},
        {"title": "no host", "url": "https:///path"},
    ]

    sources = tool_sources("acme.lookup", {"sources": items})

    assert len(sources) == 1
    assert sources[0]["title"].startswith("x evil") and len(sources[0]["title"]) == TITLE_CHARS
    many = tool_sources("acme.lookup", {"sources": [{"title": f"t{i}", "record_id": f"r{i}"} for i in range(50)]})
    assert len(many) == SOURCES_PER_RESULT


def test_source_lines_show_the_model_each_link_its_observation_does_not_name() -> None:
    sources = tool_sources("acme_support.find_tickets", {"sources": [
        {"title": "Refund delayed", "url": "https://desk.example.com/t/42"},
        {"title": "Refund policy", "record_id": "KB-7"},
    ]})

    assert source_lines(sources, "Ticket https://desk.example.com/t/42 is open.") == (
        "Sources:\n- Refund policy <KB-7>\n\n")
    assert source_lines(sources, "https://desk.example.com/t/42 and KB-7") == ""
    assert source_lines(tool_sources("core.search_artifacts", SEARCH), "") == ""


def test_summary_rows_carry_link_sources_and_the_model_reads_them() -> None:
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.tool_call", "status": "success", "result": WEB}],
        tool_calls=[{"tool_call_id": "c1", "tool_name": "core.tool_call",
                     "arguments": {"tool_name": "core.web_search", "parameters": {"query": "python release"}}}],
    )

    assert rows[0]["tool_name"] == "core.web_search"
    assert [s["title"] for s in rows[0]["sources"]] == ["What's New In Python 3.13", "Python Release Python 3.13.0"]


def test_link_citations_are_numbered_with_files_and_have_no_download_path() -> None:
    summaries = [
        {"tool_name": "core.search_artifacts", "sources": tool_sources("core.search_artifacts", SEARCH)[:1]},
        {"tool_name": "core.web_search", "sources": tool_sources("core.web_search", WEB)},
        {"tool_name": "core.web_search", "sources": tool_sources("core.web_search", WEB)},
    ]

    citations = turn_citations(summaries, "Python 3.13 frees the GIL (docs.python.org).")

    assert [(c["citation_id"], c["kind"]) for c in citations] == [("S1", "file"), ("S2", "link"), ("S3", "link")]
    link = citations[1]
    assert link["label"] == "What's New In Python 3.13" and link["source"] == "core.web_search"
    assert link["url"] == "https://docs.python.org/3/whatsnew/3.13.html" and "api_path" not in link
    assert link["snippet"] == "Python 3.13 adds a new REPL. It also frees the GIL." and "passage" not in link
    assert citations[0]["api_path"] == "/api/v1/artifacts/a1/download"


def test_a_link_is_cited_by_its_url_record_id_title_or_unshared_host() -> None:
    rows = [{"tool_name": "acme.lookup", "sources": tool_sources("acme.lookup", {"sources": [
        {"title": "Refund delayed again", "url": "https://desk.example.com/t/42"},
        {"title": "Refund policy", "record_id": "KB-7"},
        {"title": "Status", "url": "https://status.example.com/"},
        {"title": "Docs A", "url": "https://docs.example.org/a"},
        {"title": "Docs B", "url": "https://docs.example.org/b"},
    ]})}]

    def cited(reply: str) -> list:
        return [c["citation_id"] for c in turn_citations(rows, reply) if c["cited"]]

    assert cited("See https://desk.example.com/t/42.") == ["S1"]
    assert cited("Policy kb-7 applies.") == ["S2"]
    assert cited("Per Refund Policy, yes.") == ["S2"]
    assert cited("Check status.example.com.") == ["S3"]
    assert cited("Status is green.") == []  # a short title alone is not enough
    assert cited("docs.example.org says so.") == []  # two links share that host
    assert cited("[B](https://docs.example.org/b)") == ["S5"]


def test_the_model_reads_a_web_searchs_links_above_its_content() -> None:
    call = {"tool_call_id": "c1", "tool_name": "core.web_search", "parameters": {"query": "python"}, "signature": "s"}
    data = AgenticLoopData(query="python", conversation_history=[
        Message(role="user", content="python"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": "c1", "tool_name": "core.web_search", "arguments_json": "{}"}]),
    ])
    motet = MagicMock()
    motet.metadata = {}
    motet.join.return_value = [{"result": WEB, "tool_outcome": {"status": "success"}}]
    with patch("motet.core.reasoning.react.loop_execution.emit_reasoning_event"):
        execute_tools_and_append_results(
            [call], [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )

    observation = next(m.content for m in data.conversation_history if m.role == "tool")
    assert observation.startswith(
        "Sources:\n- What's New In Python 3.13 <https://docs.python.org/3/whatsnew/3.13.html>\n"
        "- Python Release Python 3.13.0 <https://www.python.org/downloads/>\n\n")
    assert "Python 3.13 adds a new REPL." in observation

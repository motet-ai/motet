"""
Motet - Memories CLI search tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Unit tests for ``motet memories search``: by default it asks the
    memories API's ``GET /facts/search`` (limit 10, ``include_superseded``
    as a string) and prints each fact with its score; with
    ``--conversations`` it asks ``GET /conversations/search`` (limit 5) and
    prints the date window, each result's date, conversation and title,
    and its passages with who said them. ``--json`` prints the response;
    an empty answer says nothing matched.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - motet_sdk.cli.memories: memories_group

Usage:
    pytest tests/unit/cli/test_memories_search_cli.py
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.memories import memories_group

API = "http://localhost:8000"
BASE = f"{API}/api/v1/memories"


class _Resp:
    """Simple response stub with JSON payload."""

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _capture_api(monkeypatch: pytest.MonkeyPatch, payload: Any) -> List[Dict[str, Any]]:
    """Patch memories CLI HTTP helpers and capture requests."""
    calls: List[Dict[str, Any]] = []

    def fake_api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp(payload)

    monkeypatch.setattr("motet_sdk.cli.memories.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.memories.api_request", fake_api_request)
    return calls


def _invoke(args: List[str]) -> Any:
    return CliRunner().invoke(memories_group, [*args, "--api-url", API])


FACT_HITS = {"query": "what do I eat?", "count": 1, "hits": [{"score": 0.6234, "fact": {
    "id": "f-1", "text": "I am vegetarian", "kind": "preference", "source": "user_stated", "status": "current",
    "owner": "you", "pinned": False, "created_at": "2026-10-12T09:00:00Z", "conflicts_with": [], "subject": "diet"}}]}

PASSAGES = {
    "query": "what did we decide about the boat last week?", "count": 1,
    "date_range": {"phrase": "last week", "start": "2026-10-05T00:00:00+00:00", "end": "2026-10-12T00:00:00+00:00"},
    "results": [{"memory_id": "x-1", "conversation_id": "conv-boat", "title": "Boat shopping",
                 "at": "2026-10-07T10:00:00+00:00", "date": "2026-10-07", "score": 0.71, "via": ["exchange"],
                 "passages": [{"speaker": "you", "text": "Should we buy the blue boat?"},
                              {"speaker": "agent", "text": "The blue boat fits your budget."}]}],
}


def test_search_asks_for_facts_by_default_and_prints_them_with_scores(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, FACT_HITS)

    result = _invoke(["search", "what do I eat?"])

    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "GET" and calls[0]["url"] == f"{BASE}/facts/search"
    assert calls[0]["params"] == {"q": "what do I eat?", "limit": 10, "include_superseded": "false"}
    assert calls[0]["headers"] == {"Authorization": "Bearer t"}
    assert "0.62  f-1" in result.output and "[diet] I am vegetarian" in result.output


def test_fact_search_passes_limit_and_superseded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"hits": [], "count": 0})

    result = _invoke(["search", "home city", "--limit", "3", "--include-superseded"])

    assert result.exit_code == 0, result.output
    assert calls[0]["params"] == {"q": "home city", "limit": 3, "include_superseded": "true"}
    assert "No fact matched." in result.output


def test_search_conversations_prints_the_window_and_who_said_what(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, PASSAGES)

    result = _invoke(["search", "--conversations", "what did we decide about the boat last week?"])

    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == f"{BASE}/conversations/search"
    assert calls[0]["params"] == {"q": "what did we decide about the boat last week?", "limit": 5}
    lines = result.output.splitlines()
    assert lines[0] == "Dates: 2026-10-05T00:00:00+00:00 to 2026-10-12T00:00:00+00:00 (last week)"
    assert lines[1].startswith("2026-10-07  conv-boat  Boat shopping") and "(score 0.71)" in lines[1]
    assert lines[2:] == ["    you: Should we buy the blue boat?", "    agent: The blue boat fits your budget."]


def test_search_conversations_with_nothing_found_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"results": [], "count": 0, "date_range": None})

    result = _invoke(["search", "--conversations", "--limit", "2", "the boat"])

    assert result.exit_code == 0, result.output
    assert calls[0]["params"] == {"q": "the boat", "limit": 2}
    assert result.output.strip() == "Nothing in your conversations matched."


@pytest.mark.parametrize("flags, payload", [([], FACT_HITS), (["--conversations"], PASSAGES)])
def test_search_json_prints_the_response(monkeypatch: pytest.MonkeyPatch, flags: List[str],
                                         payload: Dict[str, Any]) -> None:
    _capture_api(monkeypatch, payload)

    result = _invoke(["search", *flags, "boat", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == payload

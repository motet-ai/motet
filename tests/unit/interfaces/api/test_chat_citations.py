"""
Motet - Chat Citations Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A non-streaming chat reply carries the turn's citations from its end
    frame (``citations``), typed as ``TurnCitation``: file places and links;
    a turn whose tools gave no sources has an empty list.

Dependencies:
    - fastapi.testclient: the chat route in process
    - motet.interfaces.api.v1.chat: ChatResponse, TurnCitation

Usage:
    pytest tests/unit/interfaces/api/test_chat_citations.py -q

Notes:
    - The principal dependency and the stack are replaced; nothing reaches Redis or a worker.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from motet.core.agents import resolve_agent_id
from motet.core.types import Principal, Response
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.http import app

client = TestClient(app)

CITATION = {"citation_id": "S1", "kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 81,
            "snippet": "Each party's total liability is limited to USD 2,400,000.",
            "label": "msa.pdf, page 81", "tool_name": "core.search_artifacts", "api_path": "/api/v1/artifacts/a1/download", "cited": True}


def _any_agent(raw_id: Any, tenant_id: Any) -> tuple:
    """Stands in for the organization's agent lookup: every agent is known and allowed on every surface."""
    return resolve_agent_id(raw_id), SimpleNamespace(allowed_surface_ids=None), True


LINK = {"citation_id": "S1", "kind": "link", "title": "What's New In Python 3.13",
        "url": "https://docs.python.org/3/whatsnew/3.13.html", "source": "core.web_search",
        "label": "What's New In Python 3.13", "tool_name": "core.web_search", "cited": True}
_EMPTY = {"artifact_id": None, "file": None, "title": None, "url": None, "record_id": None, "source": None,
          "page": None, "section": None, "snippet": None, "tool_name": None, "api_path": None, "project_file": False}


class _Stack:
    raw: Dict[str, Any] = {}

    def __init__(self, cfg: Any) -> None:
        self.config = cfg

    async def chat(self, msgs: Any, context: Any = None) -> Response:
        return Response(content="The cap is USD 2,400,000 (msa.pdf, page 81).", raw=type(self).raw)


@pytest.fixture
def _stack() -> Iterator[type]:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="u1", roles=["member"], tenant_id="acme", project_id="default"
    )
    with patch("motet.core.stack.MotetStack", _Stack), \
            patch("motet.interfaces.api.v1.chat._chat_agent", _any_agent), \
            patch("motet.interfaces.api.v1.chat.attach_principal_to_stack"):
        yield _Stack
    app.dependency_overrides.pop(get_current_principal, None)


def test_a_reply_carries_the_turns_file_citations(_stack: type) -> None:
    _stack.raw = {"citations": [CITATION], "stop_reason": "stop"}

    response = client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "What is the cap?"}]})

    assert response.status_code == 200, response.text
    assert response.json()["citations"] == [{**_EMPTY, **CITATION}]


def test_a_reply_carries_link_citations(_stack: type) -> None:
    _stack.raw = {"citations": [LINK], "stop_reason": "stop"}

    response = client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "What is new?"}]})

    assert response.status_code == 200, response.text
    assert response.json()["citations"] == [{**_EMPTY, **LINK}]


def test_a_reply_without_file_reads_has_no_citations(_stack: type) -> None:
    _stack.raw = {"stop_reason": "stop"}

    response = client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "hi"}]})

    assert response.status_code == 200, response.text
    assert response.json()["citations"] == []

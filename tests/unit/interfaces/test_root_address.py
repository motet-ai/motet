"""
Motet - The API's bare address

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Verifies what ``GET /`` answers: a browser is sent to Chat Explorer where
    the app serves it, and every other client is told which API answers.

Dependencies:
    - FastAPI create_app and TestClient

Usage:
    pytest tests/unit/interfaces/test_root_address.py -q

Notes:
    - Chat Explorer is served in a unit test by the dev proxy setting; no
      request reaches the proxy's target.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from motet.interfaces.http import create_app

BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


def test_a_browser_is_sent_to_chat_where_chat_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEV_VITE_PROXY", "true")
    client = TestClient(create_app())

    answer = client.get("/", headers={"Accept": BROWSER}, follow_redirects=False)

    assert answer.status_code == 302
    assert answer.headers["location"] == "/chat"
    assert "Accept" in answer.headers["vary"]


@pytest.mark.parametrize("accept", ["*/*", "application/json"])
def test_a_program_is_told_which_api_answers(monkeypatch: pytest.MonkeyPatch, accept: str) -> None:
    monkeypatch.setenv("MOTET_DEV_VITE_PROXY", "true")
    client = TestClient(create_app())

    answer = client.get("/", headers={"Accept": accept}, follow_redirects=False)

    assert answer.status_code == 200
    assert answer.json()["name"] == "Motet API"


def test_a_browser_stays_where_chat_is_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_DEV_VITE_PROXY", raising=False)
    client = TestClient(create_app())

    answer = client.get("/", headers={"Accept": BROWSER}, follow_redirects=False)

    assert answer.status_code == 200
    assert answer.json()["name"] == "Motet API"

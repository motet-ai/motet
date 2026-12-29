"""
Motet - Signed-out help: /help and /llms.txt

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Verifies what a reader who is not signed in gets from the API's address:
    ``GET /help`` redirects to the documentation and ``GET /llms.txt`` is a
    Markdown page for programs and AI agents that names the documentation,
    the apps served here and how a program signs in.

Dependencies:
    - FastAPI create_app and TestClient
    - motet.interfaces.api.shared.agent_guide: the page's text and the
      documentation address

Usage:
    pytest tests/unit/interfaces/test_signed_out_help.py -q

Notes:
    - Chat Explorer and Manage are served in a unit test by the dev proxy
      setting; no request reaches the proxy's target.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from motet.interfaces.api.shared.agent_guide import DEFAULT_DOCS_URL, docs_address, llms_text
from motet.interfaces.http import create_app


def test_help_goes_to_the_documentation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_DOCS_URL", raising=False)
    client = TestClient(create_app())

    answer = client.get("/help", follow_redirects=False)

    assert answer.status_code == 302
    assert answer.headers["location"] == DEFAULT_DOCS_URL


def test_help_goes_to_the_configured_documentation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DOCS_URL", "https://docs.example.com/motet/")
    client = TestClient(create_app())

    answer = client.get("/help", follow_redirects=False)

    assert answer.headers["location"] == "https://docs.example.com/motet"


@pytest.mark.parametrize("value", ["javascript:alert(1)", "//evil.example", "docs.example.com", "ftp://x.example"])
def test_an_address_that_is_not_http_is_refused(value: str) -> None:
    assert docs_address(value) == DEFAULT_DOCS_URL


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_address_is_the_default(value: str | None) -> None:
    assert docs_address(value) == DEFAULT_DOCS_URL


def test_llms_txt_needs_no_sign_in_and_names_what_is_here(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_DOCS_URL", raising=False)
    monkeypatch.setenv("MOTET_DEV_VITE_PROXY", "true")
    client = TestClient(create_app())

    answer = client.get("/llms.txt", headers={"Host": "my.example.com", "X-Forwarded-Proto": "https"})

    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/markdown")
    body = answer.text
    assert body.startswith("# Motet\n")
    assert f"({DEFAULT_DOCS_URL}/llms.txt)" in body
    assert "(https://my.example.com/chat)" in body
    assert "(https://my.example.com/manage)" in body
    assert "(https://my.example.com/openapi.json)" in body
    assert "Authorization: Bearer" in body


def test_llms_txt_leaves_out_an_app_that_is_not_served() -> None:
    body = llms_text(base_url="http://localhost:8000/", docs_url=DEFAULT_DOCS_URL,
                     serves_chat=False, serves_manage=False)

    assert "/chat)" not in body
    assert "/manage)" not in body
    assert "(http://localhost:8000/docs)" in body

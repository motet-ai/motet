"""
Motet - Unit tests for the get-news example bundle's fetch step

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    ``get-news.fetch_articles`` fans out one fetch per source with
    ``motet.apply``. A fetch that failed comes back as an ``_error`` entry
    in that source's place; the step reports it as a failure with the
    source's URL and the error's message, and keeps the fetched articles.
    Every fetch failing fails the apply, which becomes a failure per source.
    ``get-news.fetch_source`` reports a bot-check page as a failed fetch.

Dependencies:
    - motet_sdk.testing.MockMotetContext: the SDK's test context
    - importlib: loads the bundle module under its canonical package name

Usage:
    pytest tests/unit/bundles/test_get_news_bundle.py -q
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from motet_sdk.testing import MockMotetContext

COMMANDS = Path(__file__).resolve().parents[3] / "motet-sdk" / "examples" / "bundles" / "get-news-tools" / "commands"


def _load(stem: str) -> Any:
    for name, path in (("bundle", None), ("bundle.get-news", None), ("bundle.get-news.commands", str(COMMANDS))):
        module = sys.modules.setdefault(name, types.ModuleType(name))
        if not hasattr(module, "__path__"):
            module.__path__ = []  # type: ignore[attr-defined]
        if path and path not in module.__path__:  # type: ignore[attr-defined]
            module.__path__.append(path)  # type: ignore[attr-defined]
    name = f"bundle.get-news.commands.{stem}"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, COMMANDS / f"{stem}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def fetch_mod() -> Any:
    return _load("fetch_articles")


def _data(fetch_mod: Any) -> Any:
    return fetch_mod.FetchArticlesData(topic="t", sources=[{"url": "https://a.test"}, {"url": "https://b.test"}])


def test_a_fetch_the_platform_failed_is_named_with_its_source_and_error(fetch_mod: Any) -> None:
    motet = MockMotetContext()
    motet.apply = Mock(return_value=[
        {"ok": True, "url": "https://a.test", "article": {"url": "https://a.test", "title": "A"}},
        {"_error": True, "error_type": "PermissionError", "message": "user grant refused"},
    ])

    result = fetch_mod.fetch_articles(_data(fetch_mod), motet)

    assert [a["url"] for a in result["articles"]] == ["https://a.test"]
    assert [(f["url"], f["error"]) for f in result["failures"]] == [("https://b.test", "user grant refused")]


def test_every_fetch_failing_is_a_failure_per_source(fetch_mod: Any) -> None:
    motet = MockMotetContext()
    motet.apply = Mock(side_effect=RuntimeError("all fetches failed"))

    result = fetch_mod.fetch_articles(_data(fetch_mod), motet)

    assert result["articles"] == []
    assert [f["url"] for f in result["failures"]] == ["https://a.test", "https://b.test"]
    assert all("all fetches failed" in f["error"] for f in result["failures"])


def test_a_bot_check_page_is_a_failed_fetch_not_an_article() -> None:
    """dev-ovh 2026-12-14: AP News answered with Cloudflare's challenge page and
    the digest listed "Just a moment..." as its first story."""
    source_mod = _load("fetch_source")
    tools = Mock()
    motet = MockMotetContext(tools=tools)
    data = source_mod.FetchSourceData(topic="t", url="https://apnews.com/search?q=t")

    tools.execute = Mock(return_value={
        "title": "Just a moment...",
        "content": "apnews.com\nPerforming security verification\n\nThis website uses a security service "
                   "to protect against malicious bots.",
    })
    blocked = source_mod.fetch_source(data, motet)
    assert blocked["ok"] is False
    assert "bot check" in blocked["error"]

    tools.execute = Mock(return_value={"title": "AP News", "content": "Lawmakers debate AI rules."})
    fetched = source_mod.fetch_source(data, motet)
    assert fetched["ok"] is True
    assert fetched["article"]["title"] == "AP News"

"""
Motet - core.http_get_browser page extraction tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Runs the link-extraction script core.http_get_browser evaluates in the page
    against a small page in a real headless Chromium, and checks that a link
    whose text sits in several block elements keeps a space between them. The
    page's text is read the same way: the whole page, whatever it marks as its
    main block.

Dependencies:
    - playwright: a real Chromium, since innerText depends on layout
    - motet.core.tools.builtin.http_get_browser: the script under test

Usage:
    pytest tests/unit/tools/test_http_get_browser_links.py -q

Notes:
    - Skips when Playwright or its Chromium is not installed on the machine.
"""

import asyncio
from typing import Any, Awaitable, Callable

import pytest

from motet.core.tools.builtin.http_get_browser import _LINKS_SCRIPT, _extract_browser_content_async

_PAGE = (
    "<html><body><main>"
    '<a href="https://example.com/story">'
    '<div class="headline">World on borrowed time with AI safety, Microsoft warns</div>'
    '<div class="summary">Microsoft president Brad Smith says the clock is running.</div>'
    "</a>"
    '<a href="https://example.com/plain">A plain inline link</a>'
    "</main></body></html>"
)


async def _on_page(html: str, read: Callable[[Any], Awaitable[Any]]) -> Any:
    playwright_api = pytest.importorskip("playwright.async_api")
    async with playwright_api.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True)
        except Exception as exc:  # no browser binary on this machine
            pytest.skip(f"Chromium not available: {exc}")
        try:
            page = await browser.new_page()
            await page.set_content(html)
            return await read(page)
        finally:
            await browser.close()


def test_a_cards_block_children_keep_a_space_between_them() -> None:
    links = {link["url"]: link["text"] for link in asyncio.run(_on_page(_PAGE, lambda page: page.evaluate(_LINKS_SCRIPT)))}
    assert links["https://example.com/story"] == (
        "World on borrowed time with AI safety, Microsoft warns "
        "Microsoft president Brad Smith says the clock is running."
    )
    assert links["https://example.com/plain"] == "A plain inline link"


def test_the_whole_page_is_its_text_whatever_it_marks_as_its_article() -> None:
    """CNN's front page marks its "Gas prices" widget as its one article; the tool returned those 95 characters."""
    body = '<nav>Menu</nav><article>Gas prices $3.40</article><div role="main">The stories</div>'
    result = asyncio.run(_on_page(f"<html><body>{body}</body></html>",
                                  lambda page: _extract_browser_content_async(page, "auto", True, False)))
    assert result["main_content"].split("\n") == ["Menu", "Gas prices $3.40", "The stories"]
    assert result["links"] == []

"""
Motet - core.http_get_browser link text tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Runs the link-extraction script core.http_get_browser evaluates in the page
    against a small page in a real headless Chromium, and checks that a link
    whose text sits in several block elements keeps a space between them.

Dependencies:
    - playwright: a real Chromium, since innerText depends on layout
    - motet.core.tools.builtin.http_get_browser: the script under test

Usage:
    pytest tests/unit/tools/test_http_get_browser_links.py -q

Notes:
    - Skips when Playwright or its Chromium is not installed on the machine.
"""

import asyncio

import pytest

from motet.core.tools.builtin.http_get_browser import _LINKS_SCRIPT

_PAGE = (
    "<html><body><main>"
    '<a href="https://example.com/story">'
    '<div class="headline">World on borrowed time with AI safety, Microsoft warns</div>'
    '<div class="summary">Microsoft president Brad Smith says the clock is running.</div>'
    "</a>"
    '<a href="https://example.com/plain">A plain inline link</a>'
    "</main></body></html>"
)


async def _links() -> list:
    playwright_api = pytest.importorskip("playwright.async_api")
    async with playwright_api.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True)
        except Exception as exc:  # no browser binary on this machine
            pytest.skip(f"Chromium not available: {exc}")
        try:
            page = await browser.new_page()
            await page.set_content(_PAGE)
            return await page.evaluate(_LINKS_SCRIPT)
        finally:
            await browser.close()


def test_a_cards_block_children_keep_a_space_between_them() -> None:
    links = {link["url"]: link["text"] for link in asyncio.run(_links())}
    assert links["https://example.com/story"] == (
        "World on borrowed time with AI safety, Microsoft warns "
        "Microsoft president Brad Smith says the clock is running."
    )
    assert links["https://example.com/plain"] == "A plain inline link"

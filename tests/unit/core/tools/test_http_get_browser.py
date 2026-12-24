"""
Motet - Browser HTTP GET Extract Bounds Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Unit tests for ``http_get_browser``: the extract bound keeps a real page
    whole and reports its size, and ``RequestGuard`` holds every request a
    page makes to the HTTP tools' rules (a navigation of the page to the
    domain lists and the address rule, any other request to the address
    rule), aborting the ones refused. The extract reads a page's description tag
    without waiting for one.

Dependencies:
    - motet.core.tools.builtin.http_get_browser: extract bound helper, RequestGuard
    - motet.core.security.egress: the address rule, with the resolver replaced

Usage:
    pytest tests/unit/core/tools/test_http_get_browser.py
"""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from typing import Any, List, Optional

import pytest

from motet.core.security import egress
from motet.core.tools.builtin.http_get_browser import (
    MAIN_CONTENT_MAX_CHARS,
    RequestGuard,
    _bound_main_content,
    _extract_browser_content_async,
)


def test_bound_main_content_keeps_a_short_page_intact() -> None:
    text = "pricing table " * 20
    bounded = _bound_main_content(text)
    assert bounded["main_content"] == text
    assert bounded["content_length"] == len(text)
    assert bounded["truncated"] is False


def test_bound_main_content_keeps_more_than_the_old_10k_slice() -> None:
    text = "x" * 25_000
    bounded = _bound_main_content(text)
    assert bounded["truncated"] is False
    assert bounded["content_length"] == 25_000
    assert len(bounded["main_content"]) == 25_000


def test_bound_main_content_clips_at_the_extract_rail() -> None:
    text = "y" * (MAIN_CONTENT_MAX_CHARS + 4_000)
    bounded = _bound_main_content(text)
    assert bounded["truncated"] is True
    assert bounded["content_length"] == MAIN_CONTENT_MAX_CHARS + 4_000
    assert bounded["main_content"] == text[:MAIN_CONTENT_MAX_CHARS]


def test_bound_main_content_treats_empty_as_untruncated() -> None:
    bounded = _bound_main_content("")
    assert bounded == {
        "main_content": "",
        "content_length": 0,
        "truncated": False,
    }



class _Element:
    def __init__(self, text: str = "", attributes: Optional[dict] = None) -> None:
        self._text, self._attributes = text, attributes or {}

    async def get_attribute(self, name: str) -> Optional[str]:
        return self._attributes.get(name)


class _Page:
    """A loaded page: what its selectors hold now. Asking the page to wait for a tag is an error."""

    def __init__(self, elements: dict) -> None:
        self._elements = elements

    async def evaluate(self, _script: str) -> str:
        return self._elements["body"]._text

    async def query_selector(self, selector: str) -> Optional[_Element]:
        return self._elements.get(selector)

    async def get_attribute(self, selector: str, name: str) -> Optional[str]:
        raise AssertionError(f"page.get_attribute({selector!r}) waits for the tag; read the page as it is")


def test_a_page_without_a_description_tag_is_not_waited_on() -> None:
    page = _Page({"body": _Element("Example Domain")})
    result = asyncio.run(_extract_browser_content_async(page, "auto", False, False))
    assert result["main_content"] == "Example Domain"
    assert "description" not in result


def test_a_page_description_tag_is_returned() -> None:
    page = _Page({"body": _Element("The page"),
                  'meta[name="description"]': _Element(attributes={"content": "What the page is about"})})
    result = asyncio.run(_extract_browser_content_async(page, "auto", False, False))
    assert result["description"] == "What the page is about"


_PRIVATE = {"intranet.example": "10.0.0.8", "metadata.example": "169.254.169.254", "localhost": "127.0.0.1"}


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """A resolver in the test (everything public but ``_PRIVATE``), no domain lists, private addresses refused."""
    asked: List[str] = []

    def resolve(host: str, port: int, **_kwargs: Any) -> list:
        asked.append(host)
        return [(None, None, None, "", (host if host[0].isdigit() else _PRIVATE.get(host, "93.184.216.34"), port))]

    monkeypatch.setattr(egress, "socket", SimpleNamespace(getaddrinfo=resolve, SOCK_STREAM=socket.SOCK_STREAM))
    monkeypatch.setattr(egress, "private_addresses_allowed", lambda: False)
    monkeypatch.setattr(egress, "is_host_allowed", lambda url, allow, deny: "denied.example" not in url)
    return asked


class _Route:
    """A Playwright route: the request it holds and what the handler did with it."""

    def __init__(self, url: str, *, navigation: bool = False, main_frame: bool = True) -> None:
        frame = SimpleNamespace(parent_frame=None if main_frame else object())
        self.request = SimpleNamespace(url=url, is_navigation_request=lambda: navigation, frame=frame)
        self.outcome: Optional[str] = None

    async def continue_(self) -> None:
        self.outcome = "continued"

    async def abort(self, code: str) -> None:
        self.outcome = f"aborted:{code}"


def _through(guard: RequestGuard, *routes: _Route) -> List[Optional[str]]:
    async def run() -> None:
        for route in routes:
            await guard.route(route)

    asyncio.run(run())
    return [route.outcome for route in routes]


def test_the_guard_lets_public_requests_through_and_aborts_the_rest(lookups: List[str]) -> None:
    guard = RequestGuard()
    outcomes = _through(
        guard,
        _Route("https://docs.example/", navigation=True),
        _Route("https://cdn.example/app.js"),
        _Route("http://169.254.169.254/latest/meta-data/"),      # a script's fetch of cloud metadata
        _Route("http://localhost:6379/"),
        _Route("https://intranet.example/logo.png"),
        _Route("data:text/plain,hello"),
    )
    assert outcomes == ["continued", "continued", "aborted:blockedbyclient", "aborted:blockedbyclient",
                        "aborted:blockedbyclient", "continued"]
    assert guard.blocked == 3 and guard.blocked_navigation == ""


def test_a_redirect_of_the_page_to_a_private_address_is_aborted_and_named(lookups: List[str]) -> None:
    guard = RequestGuard()
    outcomes = _through(guard, _Route("https://docs.example/", navigation=True),
                        _Route("http://intranet.example/admin", navigation=True))
    assert outcomes == ["continued", "aborted:blockedbyclient"]
    assert guard.blocked_navigation == "intranet.example resolves to a private address; only public addresses are fetched"


def test_the_domain_lists_hold_the_pages_own_navigation_not_what_it_embeds(lookups: List[str]) -> None:
    guard = RequestGuard()
    outcomes = _through(guard, _Route("https://denied.example/img.png"),
                        _Route("https://denied.example/frame", navigation=True, main_frame=False),
                        _Route("https://denied.example/", navigation=True))
    assert outcomes == ["continued", "continued", "aborted:blockedbyclient"]
    assert guard.blocked_navigation == "domain denied"


def test_one_lookup_per_origin_for_a_page_load(lookups: List[str]) -> None:
    guard = RequestGuard()
    _through(guard, *[_Route(f"https://cdn.example/{n}.js") for n in range(20)], _Route("https://cdn.example:8443/x"))
    assert lookups == ["cdn.example", "cdn.example"]


def test_a_stack_that_allows_private_addresses_only_holds_the_page_to_the_domain_lists(
        lookups: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "private_addresses_allowed", lambda: True)
    guard = RequestGuard()
    outcomes = _through(guard, _Route("http://localhost:8000/", navigation=True), _Route("http://localhost:8000/app.js"),
                        _Route("https://denied.example/", navigation=True))
    assert outcomes == ["continued", "continued", "aborted:blockedbyclient"] and lookups == []


def test_a_check_that_fails_aborts_the_request(lookups: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    guard = RequestGuard()

    def broken(url: str, navigation: bool) -> Optional[str]:
        raise RuntimeError("no resolver")

    monkeypatch.setattr(guard, "_check", broken)
    assert _through(guard, _Route("https://docs.example/app.js")) == ["aborted:blockedbyclient"]


def test_a_web_socket_to_a_private_address_is_closed(lookups: List[str]) -> None:
    class _Socket:
        def __init__(self, url: str) -> None:
            self.url, self.outcome = url, ""

        async def close(self, code: int, reason: str) -> None:
            self.outcome = f"closed:{code}"

        def connect_to_server(self) -> None:
            self.outcome = "connected"

    guard = RequestGuard()
    inside, outside = _Socket("ws://localhost:9222/devtools"), _Socket("wss://stream.example/feed")

    async def run() -> None:
        await guard.web_socket(inside)
        await guard.web_socket(outside)

    asyncio.run(run())
    assert (inside.outcome, outside.outcome) == ("closed:1008", "connected") and guard.blocked == 1


def test_a_named_private_address_is_refused_before_the_browser_starts(lookups: List[str],
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import http_get_browser

    def no_browser() -> Any:
        raise AssertionError("the browser was started")

    monkeypatch.setattr(http_get_browser, "_resolve_chromium_path", no_browser)
    result = http_get_browser.run_browser({"url": "http://localhost:8000/admin"})
    assert result["status"] == "error" and "a loopback address" in result["error"]

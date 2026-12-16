"""
Motet - core.http_get body tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    What ``core.http_get`` returns for a body: an HTML page as its readable
    text (``format: raw`` keeps the markup), other text as served, a body
    that is not text named rather than decoded, a status outside 200-299 on
    the first line, and a body past ``http_get_max_bytes`` cut there with a
    line saying so. An address that does not resolve to public addresses
    only is refused before anything is sent, unless the stack allows
    private addresses, and the request connects to the addresses that were
    checked. A redirect is followed hop by hop, each address checked the
    same way first, and another host only when it resolves to public
    addresses whatever the stack allows; one that is not followed comes
    back as the redirect with the reason. ``portal_request(max_bytes=...)`` stops reading at the
    cap and says whether the body went on. ``core.http_post`` reads at most
    ``HTTP_POST_MAX_BYTES`` and marks a body cut there ``truncated``.

Dependencies:
    - motet.core.tools.builtin.http_get, http_post: run
    - motet.core.security.egress: the address rule, with the resolver replaced
    - motet.core.tools.portal_http: portal_request, PortalResponse
    - httpx.MockTransport: a server in the test

Usage:
    pytest tests/unit/core/tools/test_http_get_body.py -q
"""

from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import patch

import httpx
import pytest

from motet.core.security import egress
from motet.core.tools import portal_http
from motet.core.tools.builtin import http_get
from motet.core.tools.portal_http import PortalResponse

HTML = b"<html><head><title>Docs</title></head><body><h2>Install</h2><p>Run <code>motet up</code>.</p></body></html>"


def _get(response: PortalResponse, **params: Any) -> Dict[str, Any]:
    with patch.object(http_get, "portal_request", return_value=response), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        return http_get.run({"url": "https://docs.example/start", **params})


def test_a_web_page_comes_back_as_its_readable_text() -> None:
    result = _get(PortalResponse(200, {"content-type": "text/html; charset=utf-8"}, content=HTML))

    assert result["text"] == "# Docs\n\n## Install\n\nRun motet up."
    assert result["title"] == "Docs" and result["bytes"] == len(HTML)


def test_raw_keeps_the_markup() -> None:
    result = _get(PortalResponse(200, {"content-type": "text/html"}, content=HTML), format="raw")
    assert result["text"] == HTML.decode()


def test_json_and_plain_text_come_back_as_served() -> None:
    body = b'{"rates": [5, 9]}'
    assert _get(PortalResponse(200, {"content-type": "application/json"}, content=body))["text"] == body.decode()
    assert _get(PortalResponse(200, {"content-type": "text/plain"}, content=b"<b>x</b>"))["text"] == "<b>x</b>"


def test_a_body_that_is_not_text_is_named_not_decoded() -> None:
    result = _get(PortalResponse(200, {"content-type": "application/pdf"}, content=b"%PDF-1.7" + bytes(5000)))
    assert result["text"].startswith("[application/pdf body of 5,008 bytes: not text")


def test_an_error_status_opens_the_text() -> None:
    result = _get(PortalResponse(404, {"content-type": "text/plain"}, content=b"no such page"))
    assert result["status"] == 404
    assert result["text"] == "HTTP 404\n\nno such page"


def test_a_body_cut_at_the_cap_says_so() -> None:
    response = PortalResponse(200, {"content-type": "text/plain"}, content=b"a" * 100, truncated=True)
    with patch.object(http_get, "_max_bytes", return_value=100):
        result = _get(response)
    assert result["truncated"] is True
    assert result["text"].endswith("\n\n[stopped reading at 100 bytes; the response is longer]")


@pytest.mark.parametrize(("size", "cap", "truncated"), [(10, 4, True), (4, 4, False), (3, 4, False)])
def test_the_portal_stops_reading_at_the_cap(size: int, cap: int, truncated: bool) -> None:
    def server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * size, headers={"content-type": "text/plain"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    with patch.object(portal_http, "_get_client", return_value=client):
        response = portal_http.portal_request("GET", "https://big.example/file", max_bytes=cap)

    assert response.content == b"x" * min(size, cap)
    assert response.truncated is truncated


def test_http_get_asks_the_portal_for_the_configured_cap() -> None:
    seen: Dict[str, Any] = {}

    def fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        seen.update(kwargs)
        return PortalResponse(200, {"content-type": "text/plain"}, content=b"ok")

    with patch.object(http_get, "portal_request", side_effect=fake), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ), patch.object(http_get, "_max_bytes", return_value=1234):
        http_get.run({"url": "https://docs.example/"})
    assert seen["max_bytes"] == 1234


def test_http_post_reads_at_most_its_cap_and_says_when_it_stopped() -> None:
    from motet.core.tools.builtin import http_post

    response = PortalResponse(200, {"content-type": "text/plain"}, content=b"b" * 9000, truncated=True)
    with patch.object(http_post, "portal_request", return_value=response) as sent, patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        result = http_post.run({"url": "https://api.example/x", "json_body": {"q": 1}})

    assert sent.call_args.kwargs["max_bytes"] == http_post.HTTP_POST_MAX_BYTES
    assert result["truncated"] is True
    assert result["text"] == "b" * http_post.HTTP_POST_SHOWN_CHARS


@pytest.mark.parametrize("content_type", [
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/zip",
    "application/octet-stream",
])
def test_an_office_file_or_an_archive_is_named_not_decoded(content_type: str) -> None:
    result = _get(PortalResponse(200, {"content-type": content_type}, content=b"PK\x03\x04" + bytes(3000)))
    assert result["text"].startswith(f"[{content_type} body of 3,004 bytes: not text")


@pytest.mark.parametrize("content_type", ["application/json", "application/ld+json", "application/atom+xml",
                                          "application/xml", "text/csv; charset=utf-8", "application/x-yaml"])
def test_structured_text_types_are_read_as_text(content_type: str) -> None:
    assert _get(PortalResponse(200, {"content-type": content_type}, content=b"a: 1"))["text"] == "a: 1"


def test_a_body_with_no_content_type_is_text_unless_it_holds_binary() -> None:
    assert _get(PortalResponse(200, {}, content=b"plain words"))["text"] == "plain words"
    assert _get(PortalResponse(200, {}, content=b"\x89PNG\x00\x00" + bytes(100)))["text"].startswith("[binary body of")


#: Where the test's hosts resolve: everything public but the names listed here.
_ADDRESSES = {"intranet.example": "10.0.0.8", "metadata.example": "169.254.169.254", "localhost": "127.0.0.1"}


def _resolve(host: str, port: int, **_kwargs: Any) -> list:
    if host[0].isdigit() or ":" in host:
        return [(None, None, None, "", (host, port))]  # an address resolves to itself
    return [(None, None, None, "", (_ADDRESSES.get(host, "93.184.216.34"), port))]


def _resolver(resolve: Any) -> SimpleNamespace:
    """What ``egress`` sees as the ``socket`` module: ``resolve`` in place of the system resolver."""
    return SimpleNamespace(getaddrinfo=resolve, SOCK_STREAM=socket.SOCK_STREAM)


@pytest.fixture(autouse=True)
def _names_resolve_in_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test asks a real resolver, and the stack refuses private addresses unless a test says otherwise."""
    monkeypatch.setattr(egress, "socket", _resolver(_resolve))
    monkeypatch.setattr(egress, "private_addresses_allowed", lambda: False)


def _served(pages: Dict[str, PortalResponse], *, denied: str = "", start: str = "https://docs.example/start",
            **params: Any) -> "tuple[Dict[str, Any], list[str]]":
    """Run core.http_get against ``pages`` (address -> response); returns the result and the addresses fetched."""
    fetched: list[str] = []
    timeouts: list[float] = []

    def fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        fetched.append(url)
        timeouts.append(kwargs["timeout"])
        return pages[url]

    def allowed(url: str, allow: Any, deny: Any) -> bool:
        return not (denied and denied in url)

    with patch.object(http_get, "portal_request", side_effect=fake), patch(
        "motet.core.security.egress.is_host_allowed", side_effect=allowed
    ):
        result = http_get.run({"url": start, **params})
    assert all(0 < t <= float(params.get("timeout", 10)) for t in timeouts)
    return result, fetched


def _moved(location: str, status: int = 301) -> PortalResponse:
    return PortalResponse(status, {"content-type": "text/html", "location": location}, content=b"")


def test_a_redirect_is_followed_to_the_page() -> None:
    page = PortalResponse(200, {"content-type": "text/html"},
                          content=b"<html><body><p>See <a href='next'>next</a>.</p></body></html>")
    result, fetched = _served({"https://docs.example/start": _moved("/v2/start/", 302),
                               "https://docs.example/v2/start/": _moved("https://new.example/guide/", 308),
                               "https://new.example/guide/": page})
    assert fetched == ["https://docs.example/start", "https://docs.example/v2/start/", "https://new.example/guide/"]
    assert result["status"] == 200 and result["url"] == "https://new.example/guide/"
    # Links are made absolute against the address the page came from.
    assert "https://new.example/guide/next" in result["text"] and "HTTP 30" not in result["text"]


def test_a_page_that_did_not_move_has_no_url_field() -> None:
    result, fetched = _served({"https://docs.example/start": PortalResponse(200, {"content-type": "text/plain"},
                                                                            content=b"ok")})
    assert fetched == ["https://docs.example/start"] and "url" not in result


def test_a_redirect_to_a_refused_domain_is_not_fetched() -> None:
    result, fetched = _served({"https://docs.example/start": _moved("https://internal.example/admin")},
                              denied="internal.example")
    assert fetched == ["https://docs.example/start"]
    assert result["status"] == 301 and "url" not in result
    assert result["text"].startswith(
        "HTTP 301\nLocation: https://internal.example/admin (not followed: domain denied)\n\n")


@pytest.mark.parametrize("host, why", [("intranet.example", "a private address"),
                                       ("metadata.example", "a link-local address"),
                                       ("localhost", "a loopback address"),
                                       ("10.1.2.3", "a private address")])
@pytest.mark.parametrize("allowed_private", [False, True])
def test_a_redirect_to_another_host_that_is_not_public_is_not_fetched(host: str, why: str,
                                                                       allowed_private: bool) -> None:
    """The page chose that host, not the caller: refused even on a stack that allows private addresses."""
    pages = {"https://docs.example/start": _moved(f"http://{host}/latest/meta-data/")}
    fetched: list[str] = []

    def fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        fetched.append(url)
        return pages[url]

    with patch.object(http_get, "portal_request", side_effect=fake), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ), patch.object(egress, "private_addresses_allowed", return_value=allowed_private):
        result = http_get.run({"url": "https://docs.example/start"})
    assert fetched == ["https://docs.example/start"] and result["status"] == 301
    verb = "is" if host[0].isdigit() else "resolves to"
    assert f"(not followed: {host} {verb} {why}" in result["text"]
    assert "only public addresses are fetched" in result["text"]


def test_on_a_stack_that_allows_private_addresses_a_named_local_service_and_its_own_redirects_are_fetched() -> None:
    """The caller named the local service; it may redirect to its own pages. Nothing is pinned."""
    page = PortalResponse(200, {"content-type": "text/plain"}, content=b"ok")
    pinned: list[Any] = []

    def fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        pinned.append(kwargs["pinned_addresses"])
        return {"http://localhost:8000/docs": _moved("/docs/"), "http://localhost:8000/docs/": page}[url]

    with patch.object(http_get, "portal_request", side_effect=fake), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ), patch.object(egress, "private_addresses_allowed", return_value=True):
        result = http_get.run({"url": "http://localhost:8000/docs"})
    assert result["status"] == 200 and result["url"] == "http://localhost:8000/docs/"
    assert pinned == [None, None]


@pytest.mark.parametrize("url, why", [("http://localhost:8000/docs", "a loopback address"),
                                      ("http://127.0.0.1:6379/", "a loopback address"),
                                      ("http://169.254.169.254/latest/meta-data/", "a link-local address"),
                                      ("https://intranet.example/wiki", "a private address"),
                                      ("http://[::1]:8000/", "a loopback address"),
                                      ("http://[::ffff:10.0.0.8]/", "a private address"),
                                      ("http://0.0.0.0:8000/", "a private address"),
                                      ("http://224.0.0.251/", "an address that is not public")])
def test_an_address_that_is_not_public_is_refused_before_anything_is_sent(url: str, why: str) -> None:
    from motet.core.tools.builtin import http_post

    def no_request(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a request was sent")

    with patch.object(http_get, "portal_request", side_effect=no_request), patch.object(
        http_post, "portal_request", side_effect=no_request
    ), patch("motet.core.security.egress.is_host_allowed", return_value=True):
        got = http_get.run({"url": url})
        posted = http_post.run({"url": url, "json_body": {"q": 1}})
    for result in (got, posted):
        assert result["status"] == "error"
        assert why in result["error"] and "only public addresses are fetched" in result["error"]
    # The reason names the kind of address, never where an internal name resolves.
    assert "10.0.0.8" not in got["error"] or "10.0.0.8" in url


def test_a_name_that_answers_a_public_and_a_private_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def both(host: str, port: int, **_kwargs: Any) -> list:
        return [(None, None, None, "", ("93.184.216.34", port)), (None, None, None, "", ("10.0.0.8", port))]

    monkeypatch.setattr(egress, "socket", _resolver(both))
    with patch.object(http_get, "portal_request", side_effect=AssertionError("a request was sent")), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        result = http_get.run({"url": "https://mixed.example/"})
    assert result["status"] == "error" and "a private address" in result["error"]


def test_the_request_connects_to_the_addresses_that_were_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each hop is resolved once, by the check, and the request is pinned to that answer."""
    from motet.core.tools.builtin import http_post

    asked: list[str] = []

    def resolve(host: str, port: int, **_kwargs: Any) -> list:
        asked.append(host)
        address = {"docs.example": ["93.184.216.34", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"],
                   "new.example": ["151.101.1.69"]}[host]
        return [(None, None, None, "", (a, port)) for a in address]

    monkeypatch.setattr(egress, "socket", _resolver(resolve))
    pinned: Dict[str, Any] = {}

    def fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        pinned[url] = kwargs["pinned_addresses"]
        if url == "https://docs.example/start":
            return _moved("https://new.example/guide")
        return PortalResponse(200, {"content-type": "text/plain"}, content=b"ok")

    with patch.object(http_get, "portal_request", side_effect=fake), patch.object(
        http_post, "portal_request", side_effect=fake
    ), patch("motet.core.security.egress.is_host_allowed", return_value=True):
        http_get.run({"url": "https://docs.example/start"})
        http_post.run({"url": "https://new.example/submit", "json_body": {}})
    assert pinned == {"https://docs.example/start": ["93.184.216.34", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"],
                      "https://new.example/guide": ["151.101.1.69"],
                      "https://new.example/submit": ["151.101.1.69"]}
    assert asked == ["docs.example", "new.example", "new.example"]


def test_an_error_in_the_address_check_refuses_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(host: str, port: int, **_kwargs: Any) -> list:
        raise RuntimeError("resolver library failed")

    monkeypatch.setattr(egress, "socket", _resolver(broken))
    with patch.object(http_get, "portal_request", side_effect=AssertionError("a request was sent")), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        result = http_get.run({"url": "https://docs.example/start"})
    assert result["status"] == "error" and "the address check for docs.example failed" in result["error"]


def test_an_address_that_is_not_a_web_address_is_refused() -> None:
    with patch.object(http_get, "portal_request", side_effect=AssertionError("a request was sent")), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        result = http_get.run({"url": "file:///etc/passwd"})
    assert result["status"] == "error" and "only http and https" in result["error"]


def test_a_redirect_to_a_host_that_does_not_resolve_is_not_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        assert url == "https://docs.example/start"
        return _moved("https://gone.example/")

    def resolve(host: str, port: int, **_kwargs: Any) -> list:
        if host == "gone.example":
            raise OSError("no such host")
        return _resolve(host, port)

    monkeypatch.setattr(egress, "socket", _resolver(resolve))
    with patch.object(http_get, "portal_request", side_effect=fake), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        result = http_get.run({"url": "https://docs.example/start"})
    assert result["status"] == 301 and "gone.example does not resolve" in result["text"]


def test_a_redirect_loop_stops_and_says_so() -> None:
    result, fetched = _served({"https://docs.example/start": _moved("/b"),
                               "https://docs.example/b": _moved("/start")})
    assert fetched == ["https://docs.example/start", "https://docs.example/b"]
    assert result["status"] == 301 and result["url"] == "https://docs.example/b"
    assert "Location: https://docs.example/start (not followed: it leads back to an address already fetched)" \
        in result["text"]


def test_at_most_five_redirects_are_followed() -> None:
    pages = {"https://docs.example/start": _moved("/hop1")}
    pages.update({f"https://docs.example/hop{n}": _moved(f"/hop{n + 1}") for n in range(1, 9)})
    result, fetched = _served(pages)
    assert len(fetched) == http_get.MAX_REDIRECTS + 1 == 6
    assert "(not followed: more than 5 redirects)" in result["text"]


def test_a_redirect_to_something_that_is_not_a_web_address_is_returned_as_it_is() -> None:
    result, fetched = _served({"https://docs.example/start": _moved("mailto:docs@docs.example")})
    assert len(fetched) == 1 and result["status"] == 301
    assert result["text"].startswith("HTTP 301\nLocation: mailto:docs@docs.example\n\n")


def test_a_300_or_304_is_not_followed() -> None:
    result, fetched = _served({"https://docs.example/start": _moved("/other", 300)})
    assert len(fetched) == 1 and result["status"] == 300


def test_http_post_says_truncated_when_the_shown_text_is_not_the_whole_body() -> None:
    from motet.core.tools.builtin import http_post

    def post(response: PortalResponse) -> Dict[str, Any]:
        with patch.object(http_post, "portal_request", return_value=response), patch(
            "motet.core.security.egress.is_host_allowed", return_value=True
        ):
            return http_post.run({"url": "https://api.example/x", "json_body": {"q": 1}})

    assert post(PortalResponse(200, {"content-type": "text/plain"}, content=b"c" * 6000))["truncated"] is True
    assert "truncated" not in post(PortalResponse(200, {"content-type": "text/plain"}, content=b"c" * 100))

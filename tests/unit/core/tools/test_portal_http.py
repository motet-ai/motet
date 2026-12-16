"""
Motet - Yielding HTTP Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Unit tests for portal-aware HTTP used by core.http_get / http_post,
    portal_request_many (several requests at once on the pooled client), and
    PortalResponse.text, decoded from the body only when read.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from motet.core.tools.builtin import http_get
from motet.core.tools.portal_http import PortalResponse


def test_http_get_uses_portal_request() -> None:
    seen: Dict[str, Any] = {}

    def _fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        seen["method"] = method
        seen["url"] = url
        return PortalResponse(
            status_code=200,
            headers={"content-type": "text/plain"},
            text="ok",
        )

    with patch.object(http_get, "portal_request", side_effect=_fake), patch(
        "motet.core.security.egress.is_host_allowed", return_value=True
    ):
        result = http_get.run({"url": "https://example.com", "timeout": 5})

    assert seen["method"] == "GET"
    assert seen["url"] == "https://example.com"
    assert result.get("status") == 200
    assert result.get("text") == "ok"


def test_http_get_requires_url() -> None:
    result = http_get.run({})
    assert result.get("status") == "error"
    assert "url" in str(result.get("error") or "")


def test_portal_request_omits_none_limits() -> None:
    """httpx.AsyncClient rejects limits=None (image URL downloads omit limits)."""
    import httpx

    from motet.core.tools.portal_http import portal_request

    seen: Dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def request(self, method: str, url: str, **_kwargs: Any) -> Any:
            class _Resp:
                status_code = 200
                headers = {"content-type": "text/plain"}
                encoding = "utf-8"
                request = httpx.Request(method, url)

                async def aread(self) -> bytes:
                    return b"ok"

            return _Resp()

    with patch("motet.core.tools.portal_http.httpx.AsyncClient", _FakeClient):
        response = portal_request("GET", "https://cdn.example/i.png")

    assert "limits" not in seen
    assert response.content == b"ok"
    assert response.url == "https://cdn.example/i.png"


def test_a_response_body_is_decoded_to_text_only_when_text_is_read() -> None:
    import httpx

    from motet.core.tools.portal_http import portal_request, reset_portal_http_clients

    package = b"\x1f\x8b\x08\x00" + bytes(range(256))
    pages = {"/package": (package, "application/gzip"), "/page": ("caf\u00e9".encode("latin-1"), "text/plain; charset=latin-1")}

    def _serve(request: httpx.Request) -> httpx.Response:
        body, kind = pages[request.url.path]
        return httpx.Response(200, content=body, headers={"content-type": kind})

    real_client = httpx.AsyncClient
    reset_portal_http_clients()
    try:
        with patch("motet.core.tools.portal_http.httpx.AsyncClient",
                   lambda **kw: real_client(transport=httpx.MockTransport(_serve), **kw)):
            binary = portal_request("GET", "https://api.example/package")
            page = portal_request("GET", "https://api.example/page")
    finally:
        reset_portal_http_clients()
    assert binary.content == package and binary._text is None
    assert page.text == "caf\u00e9" and page.encoding == "latin-1"
    assert PortalResponse(status_code=200, headers={}, text="given").text == "given"


def test_portal_response_raise_for_status_keeps_url() -> None:
    from motet.core.tools.portal_http import PortalResponse

    err = PortalResponse(
        status_code=503,
        headers={},
        text="busy",
        content=b"busy",
        url="https://api.example/ia",
        method="GET",
    )
    try:
        err.raise_for_status()
    except Exception as exc:
        assert "https://api.example/ia" in str(exc)
        assert exc.request.url.host == "api.example"  # type: ignore[attr-defined]
        assert exc.response.content == b"busy"  # type: ignore[attr-defined]
    else:
        raise AssertionError("expected HTTPStatusError")


def test_portal_request_many_answers_each_url_in_order_and_keeps_its_cap() -> None:
    """Every URL gets its response or its own exception; at most ``concurrency`` are in flight."""
    import asyncio

    import httpx

    from motet.core.tools.portal_http import portal_request_many, reset_portal_http_clients

    in_flight = {"now": 0, "most": 0}

    class _FakeClient:
        is_closed = False

        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def request(self, method: str, url: str, **_kwargs: Any) -> Any:
            in_flight["now"] += 1
            in_flight["most"] = max(in_flight["most"], in_flight["now"])
            await asyncio.sleep(0.01)
            in_flight["now"] -= 1
            if url.endswith("/bad"):
                raise httpx.ReadError("closed")

            class _Resp:
                status_code = 200
                headers: Dict[str, str] = {}
                encoding = "utf-8"
                request = httpx.Request(method, url)

                async def aread(self) -> bytes:
                    return url.encode()

            return _Resp()

    reset_portal_http_clients()
    urls = [f"https://api.example/{n}" for n in range(5)] + ["https://api.example/bad"]
    with patch("motet.core.tools.portal_http.httpx.AsyncClient", _FakeClient):
        answers = portal_request_many("GET", urls, concurrency=2)
    reset_portal_http_clients()

    assert [a.content.decode() for a in answers[:5]] == urls[:5]
    assert isinstance(answers[5], httpx.ReadError)
    assert in_flight["most"] == 2


def _pinned_client(server: Any) -> Any:
    import httpx

    return httpx.AsyncClient(transport=httpx.MockTransport(server))


def test_a_pinned_request_connects_to_the_checked_address_and_still_names_the_host() -> None:
    """The address is where it connects; the Host header, the TLS name and the answer's URL stay the host's."""
    import httpx

    from motet.core.tools import portal_http

    seen: Dict[str, Any] = {}

    def server(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), host=request.headers["host"], sni=request.extensions.get("sni_hostname"),
                    agent=request.headers.get("user-agent"))
        return httpx.Response(200, content=b"ok")

    with patch.object(portal_http, "_get_client", return_value=_pinned_client(server)):
        response = portal_http.portal_request("GET", "https://docs.example:8443/a?b=1", headers={"User-Agent": "t"},
                                              pinned_addresses=["93.184.216.34"], max_bytes=100)

    assert seen == {"url": "https://93.184.216.34:8443/a?b=1", "host": "docs.example:8443", "sni": "docs.example",
                    "agent": "t"}
    assert response.url == "https://docs.example:8443/a?b=1" and response.content == b"ok"


def test_a_pinned_request_to_an_ipv6_address_and_a_plain_http_one() -> None:
    import httpx

    from motet.core.tools import portal_http

    seen: List[Any] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers["host"], request.extensions.get("sni_hostname")))
        return httpx.Response(200, content=b"ok")

    with patch.object(portal_http, "_get_client", return_value=_pinned_client(server)):
        portal_http.portal_request("POST", "http://docs.example/x", pinned_addresses=["2606:2800:21f::1"], json={})
    assert seen == [("http://[2606:2800:21f::1]/x", "docs.example", None)]


def test_a_pinned_request_tries_the_next_checked_address_when_one_does_not_connect() -> None:
    import httpx

    from motet.core.tools import portal_http

    tried: List[str] = []

    def server(request: httpx.Request) -> httpx.Response:
        tried.append(request.url.host)
        if request.url.host != "93.184.216.36":
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(200, content=b"ok")

    with patch.object(portal_http, "_get_client", return_value=_pinned_client(server)):
        response = portal_http.portal_request(
            "GET", "https://docs.example/", pinned_addresses=["93.184.216.34", "93.184.216.35", "93.184.216.36"])
        assert response.status_code == 200 and tried == ["93.184.216.34", "93.184.216.35", "93.184.216.36"]
        # No more than PINNED_ADDRESS_TRIES addresses, and then the last failure is the caller's.
        tried.clear()
        with pytest.raises(httpx.ConnectError):
            portal_http.portal_request("GET", "https://docs.example/",
                                       pinned_addresses=["10.0.0.1", "10.0.0.2", "10.0.0.3", "93.184.216.36"])
        assert tried == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_a_pinned_request_never_follows_a_redirect_itself() -> None:
    """The next address has not been checked; the caller follows redirects one checked hop at a time."""
    from motet.core.tools import portal_http

    with pytest.raises(ValueError, match="does not follow redirects"):
        portal_http.portal_request("GET", "https://docs.example/", pinned_addresses=["93.184.216.34"],
                                   follow_redirects=True)

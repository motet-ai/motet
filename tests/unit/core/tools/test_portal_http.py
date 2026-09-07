"""
Motet - Yielding HTTP Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Unit tests for portal-aware HTTP used by core.http_get / http_post.
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import patch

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
        "motet.core.security.is_host_allowed", return_value=True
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
                text = "ok"
                request = httpx.Request(method, url)

                async def aread(self) -> bytes:
                    return b"ok"

            return _Resp()

    with patch("motet.core.tools.portal_http.httpx.AsyncClient", _FakeClient):
        response = portal_request("GET", "https://cdn.example/i.png")

    assert "limits" not in seen
    assert response.content == b"ok"
    assert response.url == "https://cdn.example/i.png"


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

"""
Motet - OAuth Download Yielding HTTP Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Unit tests that core.oauth_download_url_with_token uses portal_request
    instead of a blocking httpx.Client.

Usage:
    pytest tests/unit/core/tools/test_oauth_download_portal.py -q
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import MagicMock, patch

from motet.core.tools.builtin import oauth_download_url_with_token as oauth_dl
from motet.core.tools.portal_http import PortalResponse


def test_oauth_download_uses_portal_request() -> None:
    seen: Dict[str, Any] = {}

    def _fake(method: str, url: str, **kwargs: Any) -> PortalResponse:
        seen["method"] = method
        seen["url"] = url
        seen["follow_redirects"] = kwargs.get("follow_redirects")
        return PortalResponse(
            status_code=200,
            headers={"content-type": "text/plain"},
            text="hello",
            content=b"hello",
        )

    with patch.object(oauth_dl, "portal_request", side_effect=_fake), patch.object(
        oauth_dl, "get_runtime_stack", return_value=object()
    ), patch(
        "motet.core.workers.invoker_context.resolve_current_identity",
        return_value=type(
            "Id", (), {"principal_id": "p", "tenant_id": "t", "motet_id": "m"}
        )(),
    ), patch(
        "motet.core.security.oauth_manager.get_oauth_manager"
    ) as get_mgr, patch(
        "motet.core.utils.async_helpers.run_async_safe",
        return_value={"access_token": "tok"},
    ), patch(
        "motet.core.security.is_host_allowed", return_value=True
    ):
        get_mgr.return_value = MagicMock()
        result = oauth_dl.run(
            {
                "url": "https://example.com/file.txt",
                "service_id": "zoom",
                "token_in": "authorization_header",
                "return_as": "text",
            }
        )

    assert seen["method"] == "GET"
    assert seen["url"] == "https://example.com/file.txt"
    assert seen["follow_redirects"] is True
    assert result.get("status") == 200
    assert result.get("text") == "hello"
    assert not hasattr(oauth_dl, "_get_http_client")

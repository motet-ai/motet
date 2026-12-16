"""
Motet - HTTP Tool Domain Check Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Unit tests that the outbound HTTP tools (core.http_get, core.http_post,
    core.http_get_browser) refuse a
    request when the domain allow/deny check itself raises, and that the
    shared check logs the failure with the host.

Usage:
    pytest tests/unit/core/tools/test_http_tool_egress_check.py -q
"""

from __future__ import annotations

from typing import Any, Callable, Dict
from unittest.mock import MagicMock, patch

import pytest

from motet.core.security import egress
from motet.core.tools.builtin import http_get, http_get_browser, http_post

_URL = "https://example.com/data"


def _no_request(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("outbound request was sent")


def _run_http_get() -> Dict[str, Any]:
    with patch.object(http_get, "portal_request", side_effect=_no_request):
        return http_get.run({"url": _URL})


def _run_http_post() -> Dict[str, Any]:
    with patch.object(http_post, "portal_request", side_effect=_no_request):
        return http_post.run({"url": _URL, "json_body": {"a": 1}})


def _run_http_get_browser() -> Dict[str, Any]:
    with patch.object(http_get_browser, "_resolve_chromium_path", side_effect=_no_request):
        return http_get_browser.run_browser({"url": _URL})


@pytest.mark.parametrize(
    "run_tool",
    [_run_http_get, _run_http_post, _run_http_get_browser],
    ids=["http_get", "http_post", "http_get_browser"],
)
def test_tool_refuses_when_domain_check_raises(run_tool: Callable[[], Dict[str, Any]]) -> None:
    with patch.object(egress, "is_host_allowed", side_effect=RuntimeError("bad deny list")):
        result = run_tool()

    assert result.get("status") == "error"
    message = str(result.get("error") or "")
    assert "domain check" in message
    assert "example.com" in message


def test_domain_check_failure_is_logged_with_host() -> None:
    fake_logger = MagicMock()
    with patch.object(egress, "is_host_allowed", side_effect=RuntimeError("bad deny list")), patch.object(
        egress, "logger", fake_logger
    ):
        refusal = egress.egress_refusal(_URL, tool_name="core.http_get")

    assert refusal is not None
    fake_logger.error.assert_called_once()
    kwargs = fake_logger.error.call_args.kwargs
    assert kwargs["host"] == "example.com"
    assert kwargs["tool"] == "core.http_get"
    assert kwargs["error"] == "bad deny list"
    assert kwargs["error_type"] == "RuntimeError"
    assert kwargs["exc_info"] is True


def test_domain_check_allows_and_denies() -> None:
    with patch.object(egress, "is_host_allowed", return_value=True):
        assert egress.egress_refusal(_URL, tool_name="core.http_get") is None
    with patch.object(egress, "is_host_allowed", return_value=False):
        refusal = egress.egress_refusal(_URL, tool_name="core.http_get")
    assert refusal in {"domain not allowed", "domain denied"}


def test_the_private_address_setting_is_off_unless_the_stack_turns_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.config import Config

    monkeypatch.delenv("MOTET_HTTP_TOOL_ALLOW_PRIVATE", raising=False)
    assert Config(_env_file=None).http_tool_allow_private is False
    monkeypatch.setenv("MOTET_HTTP_TOOL_ALLOW_PRIVATE", "true")
    assert Config(_env_file=None).http_tool_allow_private is True


def test_the_setting_decides_whether_the_address_rule_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, port: int, **_kwargs: Any) -> list:
        return [(None, None, None, "", ("10.0.0.8", port))]

    monkeypatch.setattr(egress, "is_host_allowed", lambda url, allow, deny: True)
    monkeypatch.setattr(egress, "private_addresses_allowed", lambda: False)
    refusal, addresses = egress.egress_destination("https://wiki.example/", tool_name="core.http_get",
                                                    resolve=resolve)
    assert refusal == "wiki.example resolves to a private address; only public addresses are fetched"
    assert addresses == []

    monkeypatch.setattr(egress, "private_addresses_allowed", lambda: True)
    assert egress.egress_destination("https://wiki.example/", tool_name="core.http_get",
                                     resolve=resolve) == (None, [])
    # A caller can still require public addresses (a redirect to a host the call did not name).
    refusal, _ = egress.egress_destination("https://wiki.example/", tool_name="core.http_get", public_only=True,
                                           resolve=resolve)
    assert refusal and "a private address" in refusal


def test_a_setting_that_cannot_be_read_refuses_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable() -> bool:
        raise RuntimeError("no settings")

    monkeypatch.setattr(egress, "is_host_allowed", lambda url, allow, deny: True)
    monkeypatch.setattr(egress, "private_addresses_allowed", unreadable)
    refusal, addresses = egress.egress_destination(_URL, tool_name="core.http_get")
    assert refusal and "the address check for example.com failed" in refusal and addresses == []

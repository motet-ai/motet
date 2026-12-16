"""
Motet - MCP tool execution tests: a tool the review does not offer is refused first

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An organization's install of an MCP server offers the tools its review
    turned on. A call of any other tool is answered on the worker, from the
    installed entry's review, before the caller's lockbox entry is asked
    about, a credential is read or the server's seat is started. The answer
    is a tool error the model reads, and the tools API answers it with
    HTTP 403. These tests cover the review's own answer
    (``review_refusal``), the order in ``core.tool_execution``'s MCP path
    and the API's mapping.

Dependencies:
    - motet.core.mcp.stream_link_client: review_refusal
    - motet.core.commands.builtin.tool: _execute_mcp_tool_via_motet
    - motet.core.mcp.gallery: not_offered_answer
    - motet.interfaces.api.v1.tools: _not_offered_exception

Usage:
    pytest tests/unit/core/mcp/test_not_offered_tool_refused_first.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.mcp import stream_link_client
from motet.core.mcp.gallery import not_offered_answer

pytestmark = pytest.mark.unit


def _tool(name: str) -> Dict[str, Any]:
    return {"name": name, "description": f"{name}.", "inputSchema": {"type": "object", "properties": {}}}


# An install held to its review: two tools offered, one the owner's install turned off.
HELD = {"config": {"command": "github-mcp", "visibility": "user"}, "list_version": "4fa",
        "tools": [_tool("search_issues"), _tool("list_pull_requests")], "tools_off": ["delete_file"]}
# The same server shared and trusted to change its tools: only what the review turned off is refused.
TRUSTED = {"config": {"command": "weather-mcp", "visibility": "tenant"}, "list_version": "9c1",
           "tools": [_tool("forecast")], "tools_off": ["set_station"], "trust_changes": True}
# A version with no stored list is not held.
NOT_HELD = {"config": {"command": "echo-mcp", "visibility": "tenant"}}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Dict[str, Any]]:
    """acme's installed servers, as this worker reads them."""
    entries = {"github": HELD, "weather": TRUSTED, "echo": NOT_HELD}

    def _installed(tenant_id: Optional[str], server_id: str) -> Optional[Dict[str, Any]]:
        return entries.get(server_id) if tenant_id == "acme" else None

    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_service", _installed)
    monkeypatch.setattr(stream_link_client, "_reviews", {})
    return entries


def test_the_review_refuses_what_it_does_not_offer(installed: Dict[str, Dict[str, Any]]) -> None:
    refusal = stream_link_client.review_refusal
    assert refusal("acme", "github", "search_issues") is None
    assert "'get_me' is not offered" in str(refusal("acme", "github", "get_me"))
    assert "'delete_file' is not offered" in str(refusal("acme", "github", "delete_file"))
    # A trusted, shared server: a tool it added runs; one the review turned off does not.
    assert refusal("acme", "weather", "radar") is None
    assert "'set_station' is turned off" in str(refusal("acme", "weather", "set_station"))


def test_the_review_says_nothing_of_a_server_it_does_not_hold(installed: Dict[str, Dict[str, Any]]) -> None:
    refusal = stream_link_client.review_refusal
    assert refusal("acme", "echo", "anything") is None
    # Not installed, or no tenant: the call's own path answers that.
    assert refusal("acme", "slack", "post_message") is None
    assert refusal("", "github", "get_me") is None


def test_a_tool_not_offered_is_answered_before_the_entry_and_the_seat(
        installed: Dict[str, Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    def _never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a tool the review does not offer reached the entry check or the MCP client")

    monkeypatch.setattr(tool_mod, "_entry_for_call", _never)
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", _never)
    motet = SimpleNamespace(tenant_id="acme", principal_id="user_1", project_id="default", task_id="t1",
                            conversation_id="c1")
    answer = tool_mod._execute_mcp_tool_via_motet(
        ToolExecutionData(tool_name="mcp.github.get_me", parameters={}), motet)
    assert answer["not_offered"] is True and answer["executed"] is False
    assert answer["service_id"] == "github" and answer["tool_name"] == "mcp.github.get_me"
    assert "mcp.github.get_me cannot run" in answer["error"] and "'get_me' is not offered" in answer["error"]
    # Recorded as the call's error result, which the model reads.
    assert tool_mod._error_result_text(answer) is not None


def test_an_offered_tool_goes_on_to_the_entry_and_the_call(
        installed: Dict[str, Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    client = SimpleNamespace(call_tool=lambda **kwargs: {"content": [{"type": "text", "text": "3 issues"}]})
    asked: List[str] = []

    def _entry(service_id: str, motet: Any) -> Tuple[None, str]:
        asked.append(service_id)
        return None, "r1"

    monkeypatch.setattr(tool_mod, "_entry_for_call", _entry)
    monkeypatch.setattr(tool_mod, "_get_mcp_tool_timeout", lambda *a: 30)
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)
    motet = SimpleNamespace(tenant_id="acme", principal_id="user_1", project_id="default", task_id="t1",
                            conversation_id="c1")
    ran = tool_mod._execute_mcp_tool_via_motet(
        ToolExecutionData(tool_name="mcp.github.search_issues", parameters={"q": "is:open"}), motet)
    assert ran["executed"] is True and asked == ["github"]


def test_the_tools_api_answers_a_tool_not_offered_with_403() -> None:
    from motet.interfaces.api.v1.tools import _invoker_error_message, _not_offered_exception

    answer = not_offered_answer("mcp.github.get_me", "the tool 'get_me' is not offered (not reviewed and turned on)")
    completed = {"status": "completed", "result": {"status": "success", "data": {**answer, "duration_ms": 12}}}
    # The command completed, so no error envelope names the refusal.
    assert _invoker_error_message(completed) is None
    refused = _not_offered_exception(completed)
    assert refused is not None and refused.status_code == 403
    assert "'get_me' is not offered" in str(refused.detail)

    ran = {"status": "completed", "result": {"status": "success", "data": {"result": {"content": []}}}}
    assert _not_offered_exception(ran) is None
    for unshaped in (None, "done", {"status": "completed"}, {"result": "text"}, {"result": {"data": [1, 2]}}):
        assert _not_offered_exception(unshaped) is None

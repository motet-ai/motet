"""
Motet - MCP tool execution: the call into MotetMCPClient matches its signature

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``core.tool_execution`` of an ``mcp.<service>.<tool>`` calls
    ``MotetMCPClient.call_tool``. A mock client accepts any keyword, so a
    removed parameter at the call site only showed on a live seat. This
    test gives the command a client autospecced from the real class: a
    keyword the client does not take fails here.

Dependencies:
    - motet.core.commands.builtin.tool: _execute_mcp_tool_via_motet
    - motet.core.mcp.client: MotetMCPClient (the spec)

Usage:
    pytest tests/unit/core/mcp/test_mcp_tool_execution_call.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.mcp.client import MotetMCPClient

pytestmark = pytest.mark.unit


def test_the_mcp_call_uses_only_parameters_the_client_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    client = create_autospec(MotetMCPClient, instance=True)
    client.call_tool.return_value = {"content": [{"type": "text", "text": "fc-lab"}]}
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)
    monkeypatch.setattr(tool_mod, "_entry_for_call", lambda service_id, motet: (None, ""))
    monkeypatch.setattr(tool_mod, "_get_mcp_tool_timeout", lambda *a: 30)
    motet = SimpleNamespace(tenant_id="acme", principal_id="user_1", project_id="default", task_id="t1",
                            conversation_id="c1", target_worker_id="core_a1")
    tool_mod._execute_mcp_tool_via_motet(
        ToolExecutionData(tool_name="mcp.everything_http_test.echo", parameters={"message": "fc-lab"}), motet
    )
    kwargs = client.call_tool.call_args.kwargs
    assert kwargs["service_id"] == "everything_http_test" and kwargs["tool_name"] == "echo"
    assert kwargs["tenant_id"] == "acme" and kwargs["params"] == {"message": "fc-lab"}


def test_the_call_names_the_entry_revision_its_worker_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server's seat serves a call only from an instance built from the entry the worker checked: the revision
    the state check answered goes with the call, and a server that acts as no person sends none."""
    from motet.core.mcp.protocol import MCPRequestMessage

    client = create_autospec(MotetMCPClient, instance=True)
    client.call_tool.return_value = {"content": [{"type": "text", "text": "ada-lovelace"}]}
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)
    monkeypatch.setattr(tool_mod, "_get_mcp_tool_timeout", lambda *a: 30)
    motet = SimpleNamespace(tenant_id="acme", principal_id="user_1", project_id="default", task_id="t1",
                            conversation_id="c1", target_worker_id="core_a1")
    for answered, sent in (("9f2c41d0a7b34e6c8d15f0a2b6c7e811", "9f2c41d0a7b34e6c8d15f0a2b6c7e811"), ("", None)):
        monkeypatch.setattr(tool_mod, "_entry_for_call", lambda service_id, motet, _r=answered: (None, _r))
        tool_mod._execute_mcp_tool_via_motet(ToolExecutionData(tool_name="mcp.github.get_me", parameters={}), motet)
        assert client.call_tool.call_args.kwargs["entry_revision"] == sent
    # It rides in the request beside the grant, and a request that names none is not checked.
    request = MCPRequestMessage(service_id="github", instance_key="github:acme:default:user_1", worker_id="m",
                                jsonrpc_request={"jsonrpc": "2.0", "id": "1", "method": "tools/call"},
                                entry_revision="9f2c41d0a7b34e6c8d15f0a2b6c7e811")
    assert request.model_dump()["entry_revision"] == "9f2c41d0a7b34e6c8d15f0a2b6c7e811"
    assert MCPRequestMessage(service_id="github", instance_key="k", worker_id="m",
                             jsonrpc_request={}).entry_revision is None

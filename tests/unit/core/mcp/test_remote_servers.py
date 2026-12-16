"""
Motet - Remote MCP Server Compile Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A remote server's ``server.yaml`` compiled to the stdio service that
    runs the bridge in its seat, the server model accepting it, its
    tool-list version naming no image, and the SDK's shape rules for the
    file. The reviewed tools a version stores and the schema shape a
    listing is checked against are ``tool_review``'s
    (``tests/unit/core/mcp/test_tool_review.py``).

Dependencies:
    - pytest
    - motet.core.mcp.remote_servers, motet.core.mcp.server_config, motet.core.mcp.tool_lists
    - motet_sdk.bundle_types.remote_server_problems

Usage:
    pytest tests/unit/core/mcp/test_remote_servers.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.mcp import remote_bridge as rb
from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict
from motet.core.mcp.remote_servers import compile_remote_service, key_credential_id
from motet.core.mcp.tool_lists import service_version
from motet_sdk.bundle_types import remote_server_problems

SCHEMA = {"type": "object", "properties": {"title": {"type": "string", "description": "The title"},
                                           "team": {"type": "string", "enum": ["eng", "ops"]}},
          "required": ["title"]}


def _server(**extra: Any) -> Dict[str, Any]:
    server: Dict[str, Any] = {
        "transport": "remote",
        "remote": {"url": "https://mcp.linear.app/mcp", "auth": "key"},
        "visibility": "tenant",
        "tools": [
            {"name": "create_issue", "description": "Create an issue", "inputSchema": SCHEMA, "state": "offered"},
            {"name": "delete_issue", "description": "Delete one", "inputSchema": {"type": "object"}, "state": "off"},
        ],
    }
    server.update(extra)
    return server


@pytest.fixture(autouse=True)
def _no_operator_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", raising=False)


def test_a_key_server_compiles_to_the_bridge_with_its_key() -> None:
    compiled = compile_remote_service("linear", _server())
    assert compiled["transport"] == "stdio"
    assert compiled["command"] == "python"  # the seat's own interpreter runs it (``seat.mcp_server``)
    assert compiled["args"] == ["-m", "motet.core.mcp.remote_bridge"]
    assert compiled["remote_url"] == "https://mcp.linear.app/mcp"
    assert compiled["env"][rb.ENV_URL] == "https://mcp.linear.app/mcp"
    assert "MOTET_REMOTE_MCP_TOOLS" not in compiled["env"]  # the seat's proxy holds the review, not the bridge
    assert compiled["auth"] == {"type": "api_key", "env_var": rb.ENV_CREDENTIAL,
                                "credential_keys": [key_credential_id("linear")]}
    assert not {"remote", "tools"} & set(compiled)


def test_a_no_auth_server_has_no_credential() -> None:
    server = _server(remote={"url": "https://mcp.example.com/mcp", "auth": "none"})
    compiled = compile_remote_service("example", server)
    assert "auth" not in compiled


@pytest.mark.parametrize("server,expected", [
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp"}, "exec_image": "i"}, "sets exec_image"),
    ({"transport": "remote"}, "no remote block"),
    ({"transport": "remote", "remote": {"url": "ftp://x"}}, "remote.url"),
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp", "auth": "basic"}}, "remote.auth"),
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp", "auth": "oauth"}, "visibility": "tenant"},
     "visibility is user"),
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp", "auth": "key"}, "lifecycle_duration": "task"},
     "lifecycle_duration is idle_timeout or conversation"),
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp", "auth": "none", "key_header": "X-Key"}},
     "key_header"),
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp"}, "tools": [{"name": "a"}, {"name": "a"}]},
     "twice"),
    ({"transport": "remote", "remote": {"url": "https://x.example/mcp"}, "tools": [{"name": "a", "state": "on"}]},
     "state must be"),
])
def test_the_sdk_holds_a_remote_server_yaml_to_its_shape(server: Dict[str, Any], expected: str) -> None:
    assert any(expected in p for p in remote_server_problems(server)), remote_server_problems(server)

def test_the_bridge_runs_from_its_seats_own_app() -> None:
    compiled = compile_remote_service("linear", _server())
    assert compiled["command"] == "python" and not compiled.get("exec_image")
    assert compiled["env"]["PYTHONPATH"] == "/app"


def test_the_operators_settings_reach_the_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", "true")
    compiled = compile_remote_service("linear", _server())
    assert compiled["env"]["MOTET_MCP_REMOTE_ALLOW_PRIVATE"] == "true"


def test_the_server_model_accepts_a_remote_server_and_its_version_names_no_image() -> None:
    raw = {**_server(), "bundle_publisher": "acme", "bundle_version": "3"}
    cfg = MCPInstanceConfig(**normalize_server_config_dict("linear", raw))
    assert cfg.remote_url == "https://mcp.linear.app/mcp"
    assert service_version(raw) == service_version(cfg)


def test_a_well_formed_remote_server_yaml_has_no_problems() -> None:
    assert remote_server_problems(_server()) == []


def test_the_platform_lints_a_remote_server() -> None:
    from motet.core.bundles.bundle_lint import _lint_mcp_server
    from motet.core.mcp.tenant_server_admin import bundle_files, server_definition

    server = server_definition(url="https://mcp.example.com/mcp", auth="none", visibility="tenant",
                               tools=[{"name": "search", "state": "offered"}])
    files = {name: text if isinstance(text, bytes) else text.encode()
             for name, text in bundle_files("example", server, version="1.0.0").items()}
    assert _lint_mcp_server(files) == []

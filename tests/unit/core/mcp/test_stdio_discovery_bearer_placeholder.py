"""
Motet - MCP Stdio Discovery Bearer Placeholder Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    In discovery mode (tools/list before any user has authorised), a server
    whose ``auth.discovery_placeholder`` is set (one started in bearer-token
    mode) still needs a token in its environment.
    apply_stdio_discovery_bearer_placeholder puts
    __MOTET_MCP_DISCOVERY_PLACEHOLDER__ in ``auth.env_var`` when it is empty
    or an unresolved ${...} template, whatever the server is called; a real
    token is left alone, and a server that does not ask gets nothing.

Dependencies:
    - motet.core.mcp.server_config: MCPInstanceConfig, ServiceAuthConfig,
      AuthType, and apply_stdio_discovery_bearer_placeholder under test

Usage:
    pytest tests/unit/core/mcp/test_stdio_discovery_bearer_placeholder.py -q

Notes:
    - The helper mutates the env_vars dict it is given; each test copies
      cfg.env first and asserts on the copy.
    - google_workspace's shape is exercised (OAuth2 auth with
      GOOGLE_BEARER_TOKEN, per-user visibility as an OAuth service must
      have), under another server id too; no process is started.
    - The catalog file's github and google_workspace ask for it: each
      server exits at start without its token.
"""

from motet.core.mcp.server_config import (
    AuthType,
    MCPInstanceConfig,
    ServiceAuthConfig,
    apply_stdio_discovery_bearer_placeholder,
)
from motet.core.mcp.protocol import CredentialScope, Visibility


def test_placeholder_injected_when_discovery_and_templated_env() -> None:
    cfg = MCPInstanceConfig(
        service_id="google_workspace",
        transport="stdio",
        command="python",
        visibility=Visibility.USER,
        credential_scope=CredentialScope.USER,
        args=["/app/main.py", "--bearer-token-mode", "--tools", "gmail"],
        env={"GOOGLE_BEARER_TOKEN": "${GOOGLE_BEARER_TOKEN}"},
        auth=ServiceAuthConfig(
            type=AuthType.OAUTH2,
            env_var="GOOGLE_BEARER_TOKEN",
            token_field="access_token",
            discovery_placeholder=True,
        ),
    )
    for service_id in ("google_workspace", "acme_mail"):  # what server.yaml says, not the server's name
        env_vars = dict(cfg.env)
        apply_stdio_discovery_bearer_placeholder(
            discovery_mode=True,
            service_id=service_id,
            service_config=cfg,
            env_vars=env_vars,
        )
        assert env_vars["GOOGLE_BEARER_TOKEN"] == "__MOTET_MCP_DISCOVERY_PLACEHOLDER__"
    env_vars = dict(cfg.env)
    apply_stdio_discovery_bearer_placeholder(discovery_mode=False, service_id="google_workspace",
                                             service_config=cfg, env_vars=env_vars)
    assert env_vars["GOOGLE_BEARER_TOKEN"] == "${GOOGLE_BEARER_TOKEN}"  # a real instance waits for the user


def test_no_placeholder_when_real_token_present() -> None:
    cfg = MCPInstanceConfig(
        service_id="google_workspace",
        transport="stdio",
        command="python",
        visibility=Visibility.USER,
        credential_scope=CredentialScope.USER,
        args=["/app/main.py", "--bearer-token-mode"],
        env={"GOOGLE_BEARER_TOKEN": "ya29.real"},
        auth=ServiceAuthConfig(type=AuthType.OAUTH2, env_var="GOOGLE_BEARER_TOKEN", discovery_placeholder=True),
    )
    env_vars = dict(cfg.env)
    apply_stdio_discovery_bearer_placeholder(
        discovery_mode=True,
        service_id="google_workspace",
        service_config=cfg,
        env_vars=env_vars,
    )
    assert env_vars["GOOGLE_BEARER_TOKEN"] == "ya29.real"


def test_no_placeholder_for_a_server_that_does_not_ask() -> None:
    cfg = MCPInstanceConfig(
        service_id="google_workspace",
        transport="stdio",
        command="python",
        visibility=Visibility.USER,
        credential_scope=CredentialScope.USER,
        args=["/app/main.py", "--bearer-token-mode"],
        env={},
        auth=ServiceAuthConfig(type=AuthType.OAUTH2, env_var="GOOGLE_BEARER_TOKEN"),
    )
    env_vars = dict(cfg.env)
    apply_stdio_discovery_bearer_placeholder(
        discovery_mode=True,
        service_id="google_workspace",
        service_config=cfg,
        env_vars=env_vars,
    )
    assert "GOOGLE_BEARER_TOKEN" not in env_vars


def test_the_catalogs_servers_that_exit_without_a_token_list_with_the_placeholder() -> None:
    """github and google_workspace exit with no token: a publish lists them with the placeholder."""
    from pathlib import Path

    import yaml

    catalog = yaml.safe_load((Path(__file__).parents[4] / "config" / "operator_mcp_servers.yaml").read_text())
    auth = {s["service_id"]: (s.get("auth") or {}) for s in catalog["services"]}
    for server_id in ("github", "google_workspace"):
        assert auth[server_id].get("discovery_placeholder") is True, server_id

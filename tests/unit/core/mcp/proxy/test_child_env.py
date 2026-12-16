"""
Motet - MCP Child Environment Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server is third-party code: it starts with an allowlisted base
    and the service's own environment, never its owner process's. Platform
    secrets in that process's environment (vault master key, database and
    cache URLs, provider keys, the host agent token) must not reach it;
    the base (PATH, HOME, locale, CA bundles, tooling paths) and the
    service's env must. An operator may pass extra names through, but never
    a ``MOTET_*`` name. The stdio proxy spawns with that environment.

Dependencies:
    - motet.core.mcp.proxy.child_env: mcp_child_env, passthrough_names
    - motet.core.mcp.proxy.proxy: MotetMCPProxy (spawn path, stream bridge patched)

Usage:
    pytest tests/unit/core/mcp/proxy/test_child_env.py -q

Notes:
    - No child is spawned: asyncio.create_subprocess_exec is patched to
      capture the environment it was given.
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from motet.core.mcp.proxy.child_env import PASSTHROUGH_SETTING, container_env_for_image, mcp_child_env, passthrough_names

MANAGER_ENV = {
    "PATH": "/app/.venv/bin:/usr/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "NODE_PATH": "/opt/motet/npm/node_modules",
    "SSL_CERT_FILE": "/etc/ssl/cert.pem",
    "HTTPS_PROXY": "http://proxy:3128",
    # platform secrets the starting process holds
    "MOTET_VAULT_MASTER_KEY": "vault-master",
    "MOTET_LIFECYCLE_FC_TOKEN": "agent-token",
    "MOTET_POSTGRES_URL": "postgresql://motet:pw@db/motet_distributed",
    "MOTET_REDIS_URL": "rediss://:pw@cache:6379/0",
    "POSTGRES_URL": "postgresql://motet:pw@db/postgres",
    "KC_DB_PASSWORD": "kc-db",
    "KEYCLOAK_ADMIN_PASSWORD": "kc-admin",
    "OPENAI_API_KEY": "sk-openai",
    "ANTHROPIC_API_KEY": "sk-ant",
    "GOOGLE_OAUTH_CLIENT_SECRET": "oauth-secret",
    "AWS_SECRET_ACCESS_KEY": "aws",
}
SECRETS = [k for k in MANAGER_ENV if k not in ("PATH", "HOME", "LANG", "LC_ALL", "NODE_PATH", "SSL_CERT_FILE", "HTTPS_PROXY")]


def test_platform_secrets_never_reach_an_mcp_server() -> None:
    env = mcp_child_env({"ACCUWEATHER_API_KEY": "weather-key"}, source=MANAGER_ENV)
    assert not set(SECRETS) & set(env)
    assert env == {
        "PATH": "/app/.venv/bin:/usr/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "NODE_PATH": "/opt/motet/npm/node_modules", "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "HTTPS_PROXY": "http://proxy:3128", "ACCUWEATHER_API_KEY": "weather-key",
    }


def test_the_services_own_environment_wins_and_is_all_text() -> None:
    env = mcp_child_env({"HOME": "/srv/app", "PORT": 3301, "SKIP": None}, source=MANAGER_ENV)
    assert env["HOME"] == "/srv/app" and env["PORT"] == "3301" and "SKIP" not in env
    # A service may be given a credential by name, even one the starting process also holds.
    assert mcp_child_env({"OPENAI_API_KEY": "tenant-key"}, source=MANAGER_ENV)["OPENAI_API_KEY"] == "tenant-key"


def test_an_operator_passthrough_copies_names_but_never_a_motet_setting() -> None:
    source = {**MANAGER_ENV, "NPM_CONFIG_REGISTRY": "https://npm.internal", PASSTHROUGH_SETTING: "NPM_CONFIG_REGISTRY, MOTET_VAULT_MASTER_KEY,motet_redis_url"}
    assert passthrough_names(source) == frozenset({"NPM_CONFIG_REGISTRY"})
    env = mcp_child_env(None, source=source)
    assert env["NPM_CONFIG_REGISTRY"] == "https://npm.internal"
    assert "MOTET_VAULT_MASTER_KEY" not in env and PASSTHROUGH_SETTING not in env


def test_no_service_env_and_an_empty_manager_env_give_an_empty_environment() -> None:
    assert mcp_child_env(None, source={}) == {}


@pytest.fixture()
def manager_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in MANAGER_ENV.items():
        monkeypatch.setenv(key, value)


def _process() -> MagicMock:
    proc = MagicMock()
    proc.pid, proc.returncode = 4242, None
    proc.stdin, proc.stdout, proc.stderr = MagicMock(), MagicMock(), MagicMock()
    return proc


async def test_the_stdio_proxy_spawns_with_the_allowlist(manager_env: None) -> None:
    from motet.core.mcp.proxy.proxy import MCPServerConfig, MotetMCPProxy

    config = MCPServerConfig(server_id="weather", command="mcp-weather", args=[], env={"ACCUWEATHER_API_KEY": "weather-key"})
    with patch("motet.core.mcp.proxy.proxy.MotetMCPStreamBridge"):
        proxy = MotetMCPProxy(config, context_id="weather:default:production:user-1:conversation:c1")
    seen: Dict[str, Any] = {}

    async def spawn(*cmd: str, **kwargs: Any) -> MagicMock:
        seen.update(kwargs)
        return _process()

    with patch("motet.core.mcp.proxy.proxy.asyncio.create_subprocess_exec", side_effect=spawn):
        with patch.object(proxy, "_send_mcp_initialization", new_callable=AsyncMock):
            await proxy._start_mcp_server()
    env = seen["env"]
    assert env["ACCUWEATHER_API_KEY"] == "weather-key" and env["PATH"] == MANAGER_ENV["PATH"]
    assert not set(SECRETS) & set(env)


def test_a_child_in_an_image_root_keeps_the_images_path() -> None:
    """The owner's PATH would override the image's ENV (a venv's bin first); it is left out."""
    assert container_env_for_image({"PATH": "/usr/bin", "FOO": "1"}) == {"FOO": "1"}
    assert container_env_for_image({}) == {} and container_env_for_image(None) == {}

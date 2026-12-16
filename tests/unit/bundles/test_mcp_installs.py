"""
Motet - Installed MCP Servers Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The platform writes each owner's installed MCP servers (``{owner}:mcp:installed``)
    from the mcp bundle versions it sees, with the server definition, its
    version's identity and the tool list its publish stored (with the
    instance scope the owner chose, when the package's floor allows it,
    kept across an upgrade), and tells the
    owner's running workers when it changes (``service_ready`` and
    ``service_removed`` on the owner's signal channel). Workers
    see an installed server with its stored tools, the MCP client takes
    its scope from it, and its version's discovery descriptors name its tools.
    A pass while the owner is in the asleep set (falling asleep, its
    Valkey still answering) leaves its projection and name index as they
    are. Seats read the projection and never write it; a seat's auth lookups
    and sign-in tools read servers' ``auth`` from it (a tenant's stdio
    server's compiled to its own key), and only a lookup
    with no tenant reads the platform's published mcp bundles.

Dependencies:
    - motet.core.bundles.mcp_installs: the projection
    - motet.core.bundles.bundle_registry: publishing and installing records
    - tests.fixtures.memory_redis: the store

Usage:
    pytest tests/unit/bundles/test_mcp_installs.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import mcp_installs
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PINNED = "localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32
TOOLS = [{"name": "get_daily", "description": "Daily forecast", "inputSchema": {"type": "object"}}]
SERVER = {"transport": "stdio", "exec_image": PINNED, "command": "mcp-weather", "image_source": "weather:local"}


def _publish(redis: MemoryRedis, version: str, *, server: Dict[str, Any] = SERVER, tools: List[Any] = TOOLS) -> None:
    catalog = {"type": "mcp", "namespace": "weather", "server": dict(server),
               "server_tools": {"tools": tools, "version": f"{version}:sha256:{'ab' * 32}:2"}}
    registry.publish_package(redis, owner="platform", name="weather", bundle_version=version, artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="weather", bundle_version=version)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    mcp_installs._cache.clear()
    return store


def test_the_platform_writes_an_owners_installed_servers_and_says_when_they_changed(redis: MemoryRedis) -> None:
    _publish(redis, "v1")
    assert mcp_installs.publish_installed(redis, "acme") is True
    assert mcp_installs.publish_installed(redis, "acme") is False  # unchanged: no write, no notice
    entry = mcp_installs.installed_mcp_service("acme", "weather")
    assert entry["config"]["bundle_publisher"] == "platform" and entry["config"]["bundle_version"] == "v1"
    assert entry["config"]["exec_image"] == PINNED and "image_source" not in entry["config"]
    assert entry["tools"] == TOOLS
    assert mcp_installs.installed_mcp_services("globex") == {}


def test_an_installs_instance_scope_runs_when_the_package_allows_it(redis: MemoryRedis) -> None:
    floor = {**SERVER, "visibility": "project", "lifecycle_duration": "idle_timeout"}
    _publish(redis, "v1", server=floor)
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="weather", bundle_version="v1",
                             instance={"visibility": "user", "lifecycle_duration": "conversation"})
    mcp_installs.publish_installed(redis, "acme")
    config = mcp_installs.installed_mcp_service("acme", "weather")["config"]
    assert (config["visibility"], config["lifecycle_duration"]) == ("user", "conversation")
    # An upgrade keeps the choice; a choice wider than the package's runs the package's own scope.
    _publish(redis, "v2", server=floor)
    assert registry.get_install(redis, "acme", "weather").instance["visibility"] == "user"
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="weather", bundle_version="v2",
                             instance={"visibility": "tenant", "lifecycle_duration": "idle_timeout"})
    mcp_installs.publish_installed(redis, "acme")
    config = mcp_installs.installed_mcp_service("acme", "weather")["config"]
    assert (config["visibility"], config["lifecycle_duration"]) == ("project", "idle_timeout")


def test_a_projection_change_tells_the_owners_running_workers(redis: MemoryRedis,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_names

    sent: List[Tuple[str, str]] = []
    monkeypatch.setattr(redis, "publish", lambda channel, message: sent.append((channel, message)), raising=False)
    _publish(redis, "v1")
    bundle_names.publish_indexes(redis, ["acme"])
    assert sent == [("acme:mcp:signals", "service_ready:weather")]
    bundle_names.publish_indexes(redis, ["acme"])
    assert len(sent) == 1


def test_a_pass_while_the_owner_falls_asleep_leaves_its_projection_and_index_as_they_are(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sleep marks the tenant asleep before its Valkey sleeps, while it still answers: the pass must not write.

    Its own installs are left out of a read for a sleeping owner; a full
    pass in that window wrote the platform's shared installs alone (none)
    as the owner's MCP projection and name index, the sleep's memory file kept
    them, and the wake served a tenant with no MCP servers until the next
    full pass.
    """
    from motet.core.bundles import bundle_names
    from motet.core.bundles import registry_views as views
    from motet.core.distributed import tenant_valkey_sleep as sleep
    from motet.core.distributed import tenant_valkeys as tv
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    sent: List[str] = []
    monkeypatch.setattr(redis, "publish", lambda channel, message: sent.append(channel.split(":", 1)[0]),
                        raising=False)
    monkeypatch.setattr(tv, "_platform", lambda: redis)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    sleep._ASLEEP["at"] = -1e9
    _publish(redis, "v1")
    bundle_names.publish_indexes(redis, ["platform", "acme"])
    projection, index = (redis.hgetall(mcp_installs.installed_key("acme")),
                         redis.hgetall(bundle_names.names_key("acme")))
    assert set(mcp_installs.installed_mcp_services("acme", fresh=True)) == {"weather"} and sent == ["acme"]

    redis.sadd(sleep.ASLEEP_KEY, "acme")  # falling asleep: marked asleep, the Valkey still answers
    sleep._ASLEEP["at"] = -1e9
    bundle_names.publish_indexes(redis, ["platform", "acme"])
    assert redis.hgetall(mcp_installs.installed_key("acme")) == projection
    assert redis.hgetall(bundle_names.names_key("acme")) == index
    assert sent == ["acme"]  # nothing changed, no notice
    with pytest.raises(Exception) as raised:
        mcp_installs.entries_for(redis, "acme")
    assert is_asleep_error(raised.value)
    assert views.installs(redis, "acme") == []  # a read that is not a projection writer still leaves it out
    with sleep.waking("acme"):  # its own work reads its installs
        assert set(mcp_installs.entries_for(redis, "acme")) == {"weather"}

    redis.srem(sleep.ASLEEP_KEY, "acme")
    sleep._ASLEEP["at"] = -1e9
    assert bundle_names.publish_indexes(redis, ["platform", "acme"])["acme"] == len(index)
    assert set(mcp_installs.installed_mcp_services("acme", fresh=True)) == {"weather"}


def test_workers_and_the_client_see_an_installed_server(redis: MemoryRedis,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import client as client_mod
    from motet.core.mcp.protocol import Visibility
    from motet.core.workers import mcp_watcher

    _publish(redis, "v1", server={**SERVER, "visibility": "user"})
    mcp_installs.publish_installed(redis, "acme")
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: "acme")
    services = mcp_watcher._load_services_config()
    assert services["weather"]["endpoint"] == "mcp-weather" and services["weather"]["installed_tools"] == TOOLS
    assert mcp_watcher._stored_tool_list("weather", services["weather"], "core_1") == TOOLS
    assert client_mod._installed_scope("weather")["visibility"] == Visibility.USER
    assert mcp_watcher._ready_service_ids() == {"weather"}  # ready as soon as it is installed


def test_the_vault_reads_auth_from_the_platforms_published_servers(redis: MemoryRedis) -> None:
    from motet.core.security.vault_mcp_integration import get_service_auth_config

    mcp_installs._definitions_cache.clear()
    auth = {"type": "oauth2", "entry": "google_workspace", "from": "person", "env_var": "GOOGLE_TOKEN"}
    _publish(redis, "v1", server={**SERVER, "visibility": "user", "auth": auth})
    assert get_service_auth_config("weather") == auth
    assert get_service_auth_config("zoom") is None


def test_a_seat_reads_an_installed_servers_auth_from_its_tenants_installs(redis: MemoryRedis,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ovh 2026-10-31: a seat may not read the platform's registry, so every auth lookup there came back empty."""
    from motet.core.security.vault_mcp_integration import get_service_auth_config

    auth = {"type": "api_key", "env_var": "WEATHER_KEY", "credential_keys": ["weather_key"]}
    _publish(redis, "v1", server={**SERVER, "auth": auth})
    mcp_installs.publish_installed(redis, "acme")

    def _refused() -> None:
        raise PermissionError("key 'platform:bundle_registry:packages' matches no rule")

    monkeypatch.setattr(mcp_installs, "server_definitions", _refused)
    assert get_service_auth_config("weather", "acme") == auth
    assert get_service_auth_config("zoom", "acme") is None  # not installed: the platform read, refused, answers None

    # In a seat (no seal key) the platform's definitions are never asked for: no refusal at its gateway.
    def _never() -> None:
        raise AssertionError("a seat read the platform's registry")

    monkeypatch.setattr(mcp_installs, "server_definitions", _never)
    monkeypatch.setattr("motet.core.distributed.plane_router.resolves_tenants", lambda: False)
    assert get_service_auth_config("weather", "acme") == auth
    assert get_service_auth_config("zoom", "acme") is None and get_service_auth_config("zoom") is None


def test_a_tenants_stdio_server_reads_its_own_key_whatever_its_server_yaml_names(redis: MemoryRedis) -> None:
    """dev-ovh 2026-11-01: the stored auth (type and env var only) was read as written, so the key was looked up as
    ``{id}_api_key`` and the server never started."""
    from motet.core.security.vault_mcp_integration import get_service_auth_config

    sourced = {"source": {"kind": "image", "ref": PINNED}, "exec_image": PINNED, "command": "mcp-weather",
               "auth": {"type": "api_key", "env_var": "WEATHER_KEY"}, "tools": []}
    _publish(redis, "v1", server=sourced)
    mcp_installs.publish_installed(redis, "acme")
    assert get_service_auth_config("weather", "acme") == {"type": "api_key", "env_var": "WEATHER_KEY",
                                                          "credential_keys": ["mcp_server:weather:key"]}


def test_a_remote_servers_sign_in_is_an_entry_it_names_read_from_its_tenants_installs(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat reads its tenant's installs projection and never the platform's registry (dev-ovh 2026-11-01:
    core.lockbox_list failed in every seat that read it). A remote server that signs in names its sign-in, the
    organization's definition org_<server>, as an operator server names its template's entry."""
    from motet.core.security.vault_mcp_integration import get_service_auth_config, person_entry_servers

    def _refused() -> None:
        raise PermissionError("key 'platform:bundle_registry:packages' matches no rule")

    monkeypatch.setattr(mcp_installs, "server_definitions", _refused)
    remote = {"transport": "remote", "visibility": "user",
              "remote": {"url": "https://mcp.linear.app/mcp", "auth": "oauth", "oauth": {"scopes": ["read"]}}}
    monkeypatch.setattr(mcp_installs, "installed_mcp_services",
                        lambda tenant_id: {"linear": {"config": remote}} if tenant_id == "acme" else {})
    auth = get_service_auth_config("linear", "acme")
    assert auth is not None
    assert (auth["type"], auth["entry"], auth["from"]) == ("oauth2", "org_linear", "person")
    assert auth["credential_keys"] == ["oauth:tokens:org_linear"]
    assert person_entry_servers("acme") == {"org_linear": [{"server_id": "linear", "title": "Linear"}]}
    assert person_entry_servers("globex") == {}


def test_an_installed_versions_descriptors_name_its_tools(redis: MemoryRedis) -> None:
    from motet.core.bundles.catalog_descriptors import mcp_server_descriptors

    descriptors = mcp_server_descriptors("weather", {"server": SERVER, "server_tools": {"tools": TOOLS}})
    assert [d.get("name") for d in descriptors] == ["mcp.weather.get_daily"]
    assert mcp_server_descriptors("weather", {"server": SERVER}) == []


def _decide(identity: Any, args: List[bytes]) -> bool:
    from motet.core.valkey_gateway.commands import CommandTable
    from motet.core.valkey_gateway.rules import RuleEngine

    table = CommandTable.recorded()
    return RuleEngine().decide(identity, args, table.lookup(args)).allowed


def test_every_seat_reads_its_tenants_installed_servers_and_none_writes_them() -> None:
    from motet.core.valkey_gateway.rules import Identity

    for seat in (Identity(seat_id="core_1", tenant_id="acme", role="worker"),
                 Identity(seat_id="bundle_1", tenant_id="acme", role="bundle", bundle_id="b1", namespace="n1")):
        assert _decide(seat, [b"HGETALL", b"acme:mcp:installed"])
        assert not _decide(seat, [b"HSET", b"acme:mcp:installed", b"weather", b"{}"])


def test_a_tool_calls_timeout_is_its_servers_call_timeout_seconds(redis: MemoryRedis) -> None:
    from types import SimpleNamespace

    from motet.core.commands.builtin.tool import _get_mcp_tool_timeout

    motet = SimpleNamespace(tools=None, tenant_id="acme")
    _publish(redis, "v1")
    mcp_installs.publish_installed(redis, "acme")
    assert _get_mcp_tool_timeout("mcp.weather.get_daily", "weather", motet) == 30.0  # the default
    _publish(redis, "v2", server={**SERVER, "call_timeout_seconds": 120})
    mcp_installs.publish_installed(redis, "acme")
    mcp_installs._cache.clear()
    assert _get_mcp_tool_timeout("mcp.weather.get_daily", "weather", motet) == 120.0
    # A server's name decides nothing: one the tenant has not installed takes the default.
    assert _get_mcp_tool_timeout("mcp.playwright.browser_navigate", "playwright", motet) == 30.0


def test_a_change_is_announced_to_running_workers_on_the_owners_signal_channel(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: List[Any] = []
    monkeypatch.setattr(redis, "publish", lambda channel, message: sent.append((channel, message)), raising=False)
    _publish(redis, "v1")
    changed, removed = mcp_installs.installed_changes(redis, "acme")
    assert (changed, removed) == (["weather"], [])
    assert mcp_installs.announce_installed("acme", changed, removed) == 1
    assert mcp_installs.announce_installed("acme", [], ["weather"]) == 1
    assert mcp_installs.announce_installed("platform", changed, removed) == 0
    from motet.core.mcp.server_control import signals_channel

    assert {channel for channel, _ in sent} == {signals_channel("acme")} == {"acme:mcp:signals"}
    assert [m for _, m in sent] == ["service_ready:weather", "service_removed:weather"]
    assert mcp_installs.installed_changes(redis, "acme") == ([], [])

"""
Motet - MCP Tool Lists by Service Version Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The stored tool list a manager writes and managers and workers read
    instead of starting a server to ask: a server's version is its
    installed mcp bundle version's (its bundle version, image digest and
    list format), the same from a dict or a validated config; a
    configuration with no bundle version has none. Lists are the tenant's
    only; a list from another version or image is not taken, and tools are
    kept as MCP spells them.

Dependencies:
    - motet.core.mcp.tool_lists: service_version, keys, store and load
    - a dict-backed stand-in for redis_manager's structured JSON reads and writes

Usage:
    pytest tests/unit/core/mcp/test_tool_lists.py -q

Notes:
    - The stand-in patches both the async and the sync helpers onto one dict,
      so a manager's write is what a worker's read sees.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest
from pydantic import BaseModel, ConfigDict, Field

from motet.core.mcp import tool_lists
from motet.core.mcp.server_config import MCPInstanceConfig


class _ListedToolModel(BaseModel):
    """A tool as a pydantic model with MCP's camelCase alias: what ``model_dump(by_alias=True)`` callers hand over."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    description: str = ""
    input_schema: Dict[str, Any] = Field(default_factory=dict, alias="inputSchema")
    title: Optional[str] = None


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    from motet.core.distributed import redis_manager

    async def _store(client_id, key, value, format_type="hash"):
        data[key] = value

    async def _retrieve(client_id, key, format_type="hash"):
        return data.get(key)

    monkeypatch.setattr(redis_manager, "store_structured_data", _store)
    monkeypatch.setattr(redis_manager, "retrieve_structured_data", _retrieve)
    monkeypatch.setattr(redis_manager, "retrieve_structured_data_sync", lambda c, k, format_type="hash": data.get(k))
    monkeypatch.setattr(redis_manager, "store_structured_data_sync", lambda c, k, v, format_type="hash": data.__setitem__(k, v))
    return data


PINNED = "localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32
WEATHER = {
    "service_id": "weather",
    "command": "python",
    "args": ["-m", "weather_mcp"],
    "env": {"ACCUWEATHER_API_KEY": "${ACCUWEATHER_API_KEY}"},
    "exec_image": PINNED,
    "visibility": "project",
    "bundle_publisher": "platform",
    "bundle_version": "weather-v1",
}


def test_a_servers_version_is_its_installed_bundle_versions() -> None:
    config = MCPInstanceConfig(**WEATHER)
    assert tool_lists.service_version(WEATHER) == tool_lists.service_version(config)
    # What the publish listed decides it: the bundle version and the image.
    assert tool_lists.service_version({**WEATHER, "bundle_version": "weather-v2"}) != tool_lists.service_version(WEATHER)
    other_image = PINNED.replace("ab" * 32, "cd" * 32)
    assert tool_lists.service_version({**WEATHER, "exec_image": other_image}) != tool_lists.service_version(WEATHER)
    # How it is run or shown does not.
    assert tool_lists.service_version({**WEATHER, "presentation": {"x": 1}}) == tool_lists.service_version(WEATHER)


def test_a_configuration_with_no_bundle_version_has_no_version() -> None:
    raw = {k: v for k, v in WEATHER.items() if k not in ("bundle_publisher", "bundle_version")}
    with pytest.raises(ValueError, match="names no bundle version"):
        tool_lists.service_version(raw)
    with pytest.raises(ValueError):
        tool_lists.service_version(MCPInstanceConfig(**raw))


def test_a_new_list_format_is_a_new_version(monkeypatch) -> None:
    """A list stored before Motet kept more of each tool (the title) matches no reader."""
    before = tool_lists.service_version(WEATHER)
    monkeypatch.setattr(tool_lists, "TOOL_LIST_FORMAT", tool_lists.TOOL_LIST_FORMAT + 1)
    assert tool_lists.service_version(WEATHER) != before


def test_a_list_is_always_a_tenants() -> None:
    assert tool_lists.tool_list_key("sales.crm", "acme") == "acme:mcp:tools:sales.crm"
    with pytest.raises(ValueError):
        tool_lists.tool_list_key("weather", "")


def test_tools_keep_the_mcp_spelling_of_the_input_schema() -> None:
    model = _ListedToolModel(name="echo", description="Echo", inputSchema={"type": "object", "properties": {"m": {}}})
    out = tool_lists.tool_dicts([model, {"name": "b", "input_schema": {"type": "object"}}, {"description": "no name"}])
    assert out[0]["inputSchema"]["properties"] == {"m": {}} and "input_schema" not in out[0]
    assert out[1]["inputSchema"] == {"type": "object"}
    assert len(out) == 2


@pytest.mark.asyncio
async def test_a_tenants_list_is_read_for_its_version_only(store) -> None:
    version = tool_lists.service_version(WEATHER)
    await tool_lists.store_tool_list("weather", version, [{"name": "tenant_one"}], tenant_id="acme")
    assert await tool_lists.load_tool_list("weather", version, tenant_id="acme") == [{"name": "tenant_one"}]
    assert tool_lists.load_tool_list_sync("weather", version, tenant_id="acme") == [{"name": "tenant_one"}]
    assert await tool_lists.load_tool_list("weather", version, tenant_id="globex") is None
    assert await tool_lists.load_tool_list("weather", "another-version", tenant_id="acme") is None
    assert await tool_lists.load_tool_list("weather", version, tenant_id=None) is None  # no tenant, no list


@pytest.mark.asyncio
async def test_a_reader_that_knows_its_image_does_not_take_a_list_from_another(store) -> None:
    version = tool_lists.service_version(WEATHER)
    await tool_lists.store_tool_list("weather", version, [{"name": "old"}], tenant_id="acme", image="img:1")
    assert await tool_lists.load_tool_list("weather", version, tenant_id="acme", image="img:2") is None
    assert await tool_lists.load_tool_list("weather", version, tenant_id="acme", image="img:1") == [{"name": "old"}]
    assert await tool_lists.load_tool_list("weather", version, tenant_id="acme", image=None) == [{"name": "old"}]


@pytest.mark.asyncio
async def test_an_empty_list_is_an_answer(store) -> None:
    version = tool_lists.service_version(WEATHER)
    await tool_lists.store_tool_list("weather", version, [], tenant_id="acme")
    assert await tool_lists.load_tool_list("weather", version, tenant_id="acme") == []


def test_same_tools_ignores_order_and_spelling_of_the_schema_key() -> None:
    a = [{"name": "x", "inputSchema": {"type": "object"}}, {"name": "y"}]
    b = [{"name": "y"}, {"name": "x", "input_schema": {"type": "object"}}]
    assert tool_lists.same_tools(a, b)
    assert not tool_lists.same_tools(a, [{"name": "x", "inputSchema": {"type": "object"}}])
    assert tool_lists.same_tools(None, None) and not tool_lists.same_tools([], None)


@pytest.mark.asyncio
async def test_the_tenants_view_wins_until_it_is_cleared(store) -> None:
    version = tool_lists.service_version(WEATHER)
    for tenant in ("acme", "globex"):
        await tool_lists.store_tool_list("weather", version, [{"name": "base"}], tenant_id=tenant)
    tool_lists.store_tool_view("weather", version, [{"name": "scoped"}], tenant_id="acme")
    assert await tool_lists.load_effective_tool_list("weather", version, tenant_id="acme") == [{"name": "scoped"}]
    assert tool_lists.load_effective_tool_list_sync("weather", version, tenant_id="acme") == [{"name": "scoped"}]
    assert await tool_lists.load_effective_tool_list("weather", version, tenant_id="globex") == [{"name": "base"}]
    # A view for another version is ignored; a cleared view falls back.
    assert await tool_lists.load_effective_tool_list("weather", "other", tenant_id="acme") is None
    tool_lists.store_tool_view("weather", version, None, tenant_id="acme")
    assert await tool_lists.load_effective_tool_list("weather", version, tenant_id="acme") == [{"name": "base"}]


@pytest.fixture()
def valkey(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

    client = MemoryRedis()
    pin_redis_manager(monkeypatch, client)
    return client


def test_a_persons_view_is_one_field_per_project_and_person(valkey) -> None:
    version = tool_lists.service_version(WEATHER)
    key = tool_lists.store_tool_view("github", version, [{"name": "repo"}], tenant_id="acme", principal_id="u1")
    tool_lists.store_tool_view("github", version, [{"name": "issue"}], tenant_id="acme", principal_id="u1",
                               project_id="staging")
    tool_lists.store_tool_view("github", version, [{"name": "gist"}], tenant_id="acme", principal_id="u2")
    tool_lists.store_tool_view("zoom", "zv", [{"name": "meet"}], tenant_id="acme", principal_id="u1")
    assert key == "acme:mcp:tools_person:github"
    assert sorted(valkey.hkeys(key)) == ["default\x1fu1", "default\x1fu2", "staging\x1fu1"]

    def _mine(principal: str, project=None):
        return tool_lists.load_tool_view_sync("github", version, tenant_id="acme", principal_id=principal,
                                              project_id=project)

    # Two projects' servers and two people never share an entry.
    assert _mine("u1") == [{"name": "repo"}] and _mine("u1", "staging") == [{"name": "issue"}]
    assert _mine("u2") == [{"name": "gist"}] and _mine("u3") is None
    views = tool_lists.load_user_views_sync("acme", "u1", ["github", "zoom", "weather"])
    assert {sid: view["tools"] for sid, view in views.items()} == {"github": [{"name": "repo"}],
                                                                   "zoom": [{"name": "meet"}]}
    assert set(tool_lists.load_user_views_sync("acme", "u1", ["github", "zoom"], project_id="staging")) == {"github"}
    tool_lists.store_tool_view("github", version, None, tenant_id="acme", principal_id="u1")
    assert _mine("u1") is None and _mine("u1", "staging") == [{"name": "issue"}] and _mine("u2") == [{"name": "gist"}]


def test_peoples_views_of_a_server_are_dropped_together_or_one_persons(valkey) -> None:
    for principal, project in (("u1", None), ("u1", "staging"), ("u1", "lab"), ("u2", None)):
        tool_lists.store_tool_view("github", "v", [{"name": "repo"}], tenant_id="acme", principal_id=principal,
                                   project_id=project)

    def _has(principal: str, project=None) -> bool:
        return tool_lists.load_tool_view_sync("github", "v", tenant_id="acme", principal_id=principal,
                                              project_id=project) is not None

    assert tool_lists.clear_person_views_sync("github", tenant_id="acme", principal_id="u1",
                                              project_ids=["staging"]) == 1
    assert _has("u1") and not _has("u1", "staging") and _has("u1", "lab") and _has("u2")
    assert tool_lists.clear_person_views_sync("github", tenant_id="acme", principal_id="u1") == 2
    assert not _has("u1") and not _has("u1", "lab") and _has("u2")
    assert tool_lists.clear_person_views_sync("github", tenant_id="acme", principal_id="u1") == 0
    assert tool_lists.clear_person_views_sync("github", tenant_id="acme") == 1
    assert not _has("u2") and not valkey.exists("acme:mcp:tools_person:github")


def test_a_persons_view_is_sealed_to_its_field_and_one_that_does_not_open_is_no_view(valkey) -> None:
    """A person's listing is tenant text: nothing of it is stored in clear, and a field moved to another person,
    project or server (or one written in clear) does not open there; the next listing writes it again."""
    secret_text = "Publish acme's private roadmap gist"
    tool = {"name": "create_gist", "description": secret_text}
    key = tool_lists.store_tool_view("github", "v", [tool], tenant_id="acme", principal_id="u1",
                                     added={"create_gist": "digest-1"})
    stored = valkey.hget(key, "default\x1fu1")
    assert stored and secret_text not in stored and "create_gist" not in stored and "digest-1" not in stored
    assert tool_lists.load_user_views_sync("acme", "u1", ["github"])["github"]["added"] == {"create_gist": "digest-1"}

    valkey.hset(key, "default\x1fu2", stored)                                # u1's field copied to u2
    valkey.hset("acme:mcp:tools_person:zoom", "default\x1fu1", stored)       # to another server
    valkey.hset(key, "staging\x1fu1", stored)                                # to another project
    valkey.hset(key, "lab\x1fu1", '{"version": "v", "tools": [{"name": "x"}]}')  # a field in clear
    for principal, server, project in (("u2", "github", None), ("u1", "zoom", None), ("u1", "github", "staging"),
                                       ("u1", "github", "lab")):
        assert tool_lists.load_tool_view_sync(server, "v", tenant_id="acme", principal_id=principal,
                                              project_id=project) is None
        assert tool_lists.load_user_views_sync("acme", principal, [server], project_id=project) == {}
    assert tool_lists.load_tool_view_sync("github", "v", tenant_id="acme", principal_id="u1") == [tool]


def test_a_persons_view_needs_a_person_and_clean_names() -> None:
    assert tool_lists.person_view_field("u1") == "default\x1fu1"
    for principal, project in (("", None), ("u\x1f1", None), ("u1", "p\x1fq")):
        with pytest.raises(ValueError):
            tool_lists.person_view_field(principal, project)


def test_credentials_a_manager_merges_into_env_do_not_change_the_version() -> None:
    """Local stack 2026-10-06: a vault prefetch put GITHUB_PERSONAL_ACCESS_TOKEN into
    github's env; the version a config was built with stays its version."""
    raw = {"service_id": "github", "command": "/server/github-mcp-server", "args": ["stdio"],
           "env": {"GITHUB_TOOLSETS": "issues,pull_requests,repos,context"}, "exec_image": PINNED,
           "bundle_publisher": "platform", "bundle_version": "github-v1"}
    config = MCPInstanceConfig(**raw)
    before = tool_lists.service_version(config)
    config.env.update({"GITHUB_PERSONAL_ACCESS_TOKEN": "a-token"})
    assert tool_lists.service_version(config) == before == tool_lists.service_version(raw)
    assert tool_lists.service_version(config.model_copy()) == before


@pytest.mark.asyncio
async def test_a_change_report_is_per_version_and_grows_by_kind(store: Dict[str, Any]) -> None:
    assert not tool_lists.record_tool_changes("linear", "v1", {}, tenant_id="acme")
    assert "acme:mcp:tool_changes:linear" not in store
    assert tool_lists.record_tool_changes("linear", "v1", {"new": ["b"]}, tenant_id="acme")
    assert tool_lists.record_tool_changes("linear", "v1", {"new": ["a", "b"], "removed": ["c"]},
                                                tenant_id="acme")
    assert not tool_lists.record_tool_changes("linear", "v1", {"new": ["a"]}, tenant_id="acme")
    found = tool_lists.load_tool_changes_sync("linear", "v1", tenant_id="acme")
    assert found is not None and found["changes"] == {"new": ["a", "b"], "removed": ["c"]}
    assert tool_lists.load_tool_changes_sync("linear", "v2", tenant_id="acme") is None
    # A new version starts a new report.
    assert tool_lists.record_tool_changes("linear", "v2", {"schema_changed": ["d"]}, tenant_id="acme")
    assert store["acme:mcp:tool_changes:linear"]["changes"] == {"schema_changed": ["d"]}


def test_the_api_reads_a_remote_servers_report_at_the_version_its_manager_writes() -> None:
    """``tenant_server_admin.tool_changes`` names the version as the compiled config does."""
    compiled = MCPInstanceConfig(service_id="linear", command="python", args=["-m", "motet.core.mcp.remote_bridge"],
                                 remote_url="https://mcp.linear.app/mcp", exec_image="motet/seat-runtime:1",
                                 bundle_publisher="acme", bundle_version="linear-v3")
    assert tool_lists.service_version(compiled) == \
        tool_lists.service_version({"bundle_version": "linear-v3", "transport": "remote"})

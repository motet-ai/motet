"""
Motet - An installed MCP server's entries in its organization's tool search: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for ``motet.core.bundles.mcp_discovery`` and the writer it
    sits in (``bundle_discovery.publish_version``): an organization's
    source for an MCP server holds the list its workers register. With no
    view and nothing turned off it is the version's own list under the
    version's marker; a tool the review turned off is left out; a trusted
    server's view adds, removes and re-describes tools; a view held to the
    review drops a removed tool and one held for a changed shape and adds
    none; a cleared view, and a view of another version, give the installed
    list back; one organization's entries never change another's or the
    platform's; a view that cannot be read writes nothing; the entries keep
    the catalog's descriptor shape; and ``sync_server`` tells the workers
    only when the entries changed.

Dependencies:
    - tests.fixtures.memory_redis: MemoryRedis and pin_redis_manager (intents, markers, locks, the view)
    - motet.core.bundles.mcp_discovery, bundle_discovery, catalog_descriptors
    - motet.core.tools.function_discovery_vector_store: a store built with
      __new__ over a retriever that records writes

Usage:
    pytest tests/unit/bundles/test_mcp_discovery.py -q

Notes:
    - The organization's install is a dict behind
      ``mcp_installs.installed_package`` and ``bundle_registry.get_install``.
    - The catalog writer runs for real against one in-memory store per catalog.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from motet.core.bundles import bundle_discovery as bd
from motet.core.bundles import bundle_registry, mcp_discovery, mcp_installs
from motet.core.bundles.catalog_descriptors import version_descriptors
from motet.core.mcp.tool_lists import service_version, tool_view_key
from motet.core.tools.catalog_publisher import source_intent_key
from tests.unit.bundles.test_bundle_discovery import _store
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

SERVER = "changing_tools_test"
VERSION = "v1"
CONFIG = {"transport": "stdio", "command": "serve", "exec_image": "registry/changing@sha256:" + "a" * 64,
          "visibility": "project"}


def _tool(name: str, description: str = "", **properties: Any) -> Dict[str, Any]:
    return {"name": name, "description": description or f"The {name} tool",
            "inputSchema": {"type": "object", "properties": properties or {"text": {"type": "string"}}}}


TOOLS = [_tool("echo"), _tool("shaped"), _tool("described"), _tool("removable")]


def _catalog_of(tools: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"type": "mcp", "namespace": SERVER, "server": dict(CONFIG), "server_tools": {"version": "l1", "tools": tools}}


def _names(descriptors: List[Dict[str, Any]]) -> List[str]:
    return sorted(str(d["name"])[len(f"mcp.{SERVER}."):] for d in descriptors)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """One Redis, each organization's install of the server, one store per catalog, the notices sent."""
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    installs: Dict[str, Dict[str, Any]] = {}
    stores: Dict[Optional[str], Any] = {}
    notified: List[Tuple[List[str], str, str]] = []

    def _entry(tenant: str) -> Optional[Dict[str, Any]]:
        install = installs.get(tenant)
        if install is None:
            return None
        off = set(install.get("tools_off") or [])
        return {"config": {**CONFIG, "bundle_publisher": "platform", "bundle_version": install["version"]},
                "tools": [t for t in TOOLS if t["name"] not in off], "list_version": "l1",
                **({"tools_off": sorted(off)} if off else {}),
                **({"trust_changes": True} if install.get("trust") else {})}

    def _installed_package(_redis: Any, owner: Any, server_id: str) -> Any:
        entry = _entry(str(owner)) if server_id == SERVER else None
        return (entry, _catalog_of(TOOLS)) if entry is not None else None

    def _get_install(_redis: Any, owner: Any, name: str) -> Any:
        install = installs.get(bundle_registry.normalize_owner(owner)) if name == SERVER else None
        return SimpleNamespace(bundle_version=install["version"]) if install else None

    monkeypatch.setattr(mcp_installs, "installed_package", _installed_package)
    monkeypatch.setattr(bundle_registry, "get_install", _get_install)
    monkeypatch.setattr("motet.core.tools.catalog_publisher.open_discovery_store",
                        lambda scope, **_kw: stores.setdefault(scope, _store(scope)))
    monkeypatch.setattr("motet.core.bundles.bundle_converge._notify",
                        lambda _redis, owners, *, bundle_id, reason: notified.append((list(owners), bundle_id, reason)))
    monkeypatch.setattr(bd, "APPLY_RETRY_SECONDS", 0.0)
    yield SimpleNamespace(redis=redis, installs=installs, stores=stores, notified=notified, entry=_entry)


def _view(world: SimpleNamespace, tenant: str, tools: Optional[List[Dict[str, Any]]], version: str = VERSION) -> None:
    key = tool_view_key(SERVER, tenant)
    if tools is None:
        world.redis.delete(key)
        return
    listed_for = service_version({**CONFIG, "bundle_version": version})
    world.redis.set(key, json.dumps({"service_id": SERVER, "version": listed_for, "tools": tools}))


def _source(world: SimpleNamespace, scope: Optional[str]) -> List[Dict[str, Any]]:
    raw = world.redis.get(source_intent_key(scope, f"bundle:{SERVER}"))
    return list(json.loads(raw).get("descriptors") or []) if raw else []


def _version_descriptors() -> List[Dict[str, Any]]:
    return version_descriptors(SERVER, _catalog_of(TOOLS), {})


def test_with_no_view_and_nothing_off_the_source_is_the_versions_own(world: SimpleNamespace) -> None:
    world.installs["acme"] = {"version": VERSION}

    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED

    assert _source(world, "acme") == _version_descriptors()
    assert bd.published_version(world.redis, "acme", SERVER) == VERSION
    assert world.notified == [(["acme"], SERVER, "discovery")]
    # Nothing changed since: nothing is written and nobody is told.
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PRESENT
    assert len(world.notified) == 1


def test_a_tool_the_review_turned_off_is_left_out_for_that_organization_only(world: SimpleNamespace) -> None:
    world.installs["acme"] = {"version": VERSION, "tools_off": ["removable"]}
    world.installs["globex"] = {"version": VERSION}
    world.installs["platform"] = {"version": VERSION}

    for scope in ("acme", "globex", None):
        assert bd.publish_version(world.redis, scope, SERVER, VERSION, _version_descriptors()) == bd.PUBLISHED

    assert _names(_source(world, "acme")) == ["described", "echo", "shaped"]
    assert bd.published_version(world.redis, "acme", SERVER).startswith(f"{VERSION}+")
    # Another organization's catalog and the platform's hold the version's whole list.
    for scope in ("globex", None):
        assert _names(_source(world, scope)) == ["described", "echo", "removable", "shaped"]
        assert bd.published_version(world.redis, scope, SERVER) == VERSION
    # A later publish of the same version (a propagate) leaves acme's entries alone.
    assert bd.publish_version(world.redis, "acme", SERVER, VERSION, _version_descriptors()) == bd.PRESENT
    assert _names(_source(world, "acme")) == ["described", "echo", "shaped"]


def test_a_trusted_servers_view_adds_removes_and_redescribes(world: SimpleNamespace) -> None:
    world.installs["acme"] = {"version": VERSION, "trust": True, "tools_off": ["shaped"]}
    world.installs["globex"] = {"version": VERSION}
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED
    assert mcp_discovery.sync_server(world.redis, "globex", SERVER) == bd.PUBLISHED
    globex_before = _source(world, "globex")

    # The running server added a tool, removed one, re-described one and still lists the one acme turned off.
    _view(world, "acme", [_tool("echo"), _tool("shaped"), _tool("described", "Says something else now"),
                          _tool("added_tool", "A tool the server added while it ran")])
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED

    source = {d["name"]: d for d in _source(world, "acme")}
    assert _names(list(source.values())) == ["added_tool", "described", "echo"]
    assert source[f"mcp.{SERVER}.described"]["description"] == "Says something else now"
    assert source[f"mcp.{SERVER}.added_tool"]["schema"]["inputSchema"]["properties"] == {"text": {"type": "string"}}
    # The entries are the catalog's ordinary descriptors: the same fields the version's own carry (G173).
    assert {frozenset(d) for d in source.values()} == {frozenset(d) for d in _version_descriptors()}
    # The catalog's documents follow: the added tool is there, the removed one gone.
    docs = " ".join(world.stores["acme"]._id_to_entry)
    assert "added_tool" in docs and "removable" not in docs
    # Another organization that runs the same server is untouched.
    assert _source(world, "globex") == globex_before
    assert world.notified[-1] == (["acme"], SERVER, "discovery")


def test_a_view_held_to_the_review_drops_tools_and_adds_none(world: SimpleNamespace) -> None:
    world.installs["acme"] = {"version": VERSION}
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED

    # As ``link_tool_view`` stores it under the review rule: the reviewed tools that are still listed and kept
    # their shape (``removable`` was removed, ``shaped`` is held). A tool the server added is never in it, and
    # one that slipped in is dropped as the view is read.
    _view(world, "acme", [_tool("echo"), _tool("described"), _tool("added_tool")])
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED

    assert _names(_source(world, "acme")) == ["described", "echo"]
    reviewed_text = {d["name"]: d["description"] for d in _version_descriptors()}
    assert all(d["description"] == reviewed_text[d["name"]] for d in _source(world, "acme"))


def test_a_cleared_view_or_one_of_another_version_gives_the_installed_list_back(world: SimpleNamespace) -> None:
    world.installs["acme"] = {"version": VERSION, "trust": True}
    _view(world, "acme", [_tool("echo"), _tool("added_tool")])
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED
    assert _names(_source(world, "acme")) == ["added_tool", "echo"]

    # The listing agrees with the installed list again, or trust was turned off: the view is gone.
    _view(world, "acme", None)
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED
    assert _source(world, "acme") == _version_descriptors()
    assert bd.published_version(world.redis, "acme", SERVER) == VERSION

    # A view kept for the version before is not this version's.
    _view(world, "acme", [_tool("echo"), _tool("added_tool")], version="v0")
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PRESENT
    assert _source(world, "acme") == _version_descriptors()


def test_a_view_that_cannot_be_read_writes_nothing(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    world.installs["acme"] = {"version": VERSION, "trust": True}
    _view(world, "acme", [_tool("echo"), _tool("added_tool")])
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.PUBLISHED
    marker = bd.published_version(world.redis, "acme", SERVER)

    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the organization's Valkey did not answer")

    monkeypatch.setattr("motet.core.distributed.redis_manager.retrieve_structured_data_sync", _down)
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == bd.FAILED
    assert _names(_source(world, "acme")) == ["added_tool", "echo"]
    assert bd.published_version(world.redis, "acme", SERVER) == marker


def test_a_server_the_organization_does_not_run_is_not_synced(world: SimpleNamespace) -> None:
    assert mcp_discovery.sync_server(world.redis, "acme", SERVER) == mcp_discovery.NOT_INSTALLED
    assert _source(world, "acme") == [] and world.notified == []


def test_a_bundle_that_is_no_mcp_server_keeps_its_descriptors_and_reads_no_install(
        world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def _unread(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a bundle with no MCP tools reads no MCP install")

    monkeypatch.setattr(mcp_installs, "installed_package", _unread)
    descriptors = [{"kind": "tool", "name": "sales.lookup", "description": "Look a customer up"}]
    assert mcp_discovery.tenant_entries(world.redis, "acme", "sales", "v3", descriptors) == (descriptors, "v3")
    # The platform's catalog is never an organization's: an MCP server's source there is the version's own.
    assert mcp_discovery.tenant_entries(world.redis, None, SERVER, VERSION, _version_descriptors()) == (
        _version_descriptors(), VERSION)

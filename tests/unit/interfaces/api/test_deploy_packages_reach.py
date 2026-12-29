"""
Motet - Deploy API Package Reach Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The deploy API carries each package version's declared reach to the
    install screen: ``permissions`` (the manifest's block as the catalog
    stores it) and ``depends_on`` (the bundles its code may call), on the
    packages listing per version and on a listed install's catalog. A
    package published without a block lists an empty one, never a missing
    key. A tools version carries ``runtime`` with ``sdk_version`` and
    ``interface_version`` from the catalog's ``bundle_process``, None
    where publish recorded none; a version without code carries None for
    all three. A read of another tenant that sleeps is refused with how to
    wake it, never answered without its installs.

Dependencies:
    - motet.interfaces.api.v1.deploy: list_packages, list_bundles
    - tests.fixtures.bundle_installs: publish and install into a MemoryRedis
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_deploy_packages_reach.py -q

Notes:
    - The routes are called as functions with a principal; no HTTP server
      is started. Live-worker discovery is stubbed to an empty fleet.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from motet.core.types import Principal
from motet.interfaces.api.v1 import deploy as deploy_api
from tests.fixtures.bundle_installs import MemoryPackageStore, install_bundle
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PLATFORM_ADMIN = Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])

SALES_PERMISSIONS: Dict[str, Any] = {
    "tools": ["core.web_search", "mcp.github.*"], "commands": [], "agents": ["core.default"], "workflows": [],
    "credentials": ["github"], "memory": "read_write", "artifacts": "own", "conversations": "none",
    "models": "infer", "events": "publish", "schedules": "none",
}


@pytest.fixture()
def published(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    from motet.core.bundles import bundle_registry as registry

    redis_client, store = MemoryRedis(), MemoryPackageStore()
    monkeypatch.setattr(registry, "_artifact_store", lambda store_=None: store_ or store)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis_client)
    monkeypatch.setattr("motet.core.bundles.registry_views.live_workers", lambda: [])
    install_bundle(redis_client, "sales", "v1", tenants=["acme"], artifact_bytes=b"sales",
                   catalog={"type": "tools", "namespace": "sales", "permissions": SALES_PERMISSIONS,
                            "depends_on": ["crm"], "exec": {"runtime": "node26"},
                            "bundle_process": {"sdk": {"name": "@motet/sdk", "version": "0.1.1"},
                                               "protocol": {"name": "motet.bundle", "version": 1, "interface": 1}}},
                   store=store)
    install_bundle(redis_client, "crm", "v1", tenants=["acme"], artifact_bytes=b"crm", store=store,
                   catalog={"type": "tools", "namespace": "crm"})
    install_bundle(redis_client, "notes", "v1", tenants=["acme"], artifact_bytes=b"notes", store=store,
                   catalog={"type": "skills", "namespace": "notes"})
    return redis_client


def _body(response: Any) -> Dict[str, Any]:
    return json.loads(response.body)


@pytest.mark.asyncio
async def test_each_listed_package_version_carries_its_declared_reach(published: MemoryRedis) -> None:
    body = _body(await deploy_api.list_packages(tenant_id="acme", principal=PLATFORM_ADMIN))
    by_name = {p["bundle_id"]: p for p in body["packages"]}
    sales = by_name["sales"]["versions"][0]
    assert sales["permissions"] == SALES_PERMISSIONS
    assert sales["depends_on"] == ["crm"]
    # A package published with no block lists an empty one, so the screen can say it reaches nothing.
    crm = by_name["crm"]["versions"][0]
    assert (crm["permissions"], crm["depends_on"]) == ({}, [])


@pytest.mark.asyncio
async def test_a_listed_installs_catalog_carries_the_same_reach(published: MemoryRedis) -> None:
    body = _body(await deploy_api.list_bundles(project_id=None, tenant_id="acme", worker_id=None, principal=PLATFORM_ADMIN))
    catalogs = {b["bundle_id"]: b["catalog"] for b in body["bundles"]}
    assert catalogs["sales"]["permissions"] == SALES_PERMISSIONS
    assert catalogs["sales"]["depends_on"] == ["crm"]
    assert (catalogs["crm"]["permissions"], catalogs["crm"]["depends_on"]) == ({}, [])


PROCESS_KEYS = ("runtime", "sdk_version", "interface_version")


@pytest.mark.asyncio
async def test_each_listed_package_version_carries_its_runtime_sdk_and_interface(published: MemoryRedis) -> None:
    body = _body(await deploy_api.list_packages(tenant_id="acme", principal=PLATFORM_ADMIN))
    versions = {p["bundle_id"]: p["versions"][0] for p in body["packages"]}
    assert tuple(versions["sales"][k] for k in PROCESS_KEYS) == ("node26", "0.1.1", 1)
    # A hosted version with no describe record: the runtime's default, nothing guessed for the rest.
    assert tuple(versions["crm"][k] for k in PROCESS_KEYS) == ("python3.14", None, None)
    assert tuple(versions["notes"][k] for k in PROCESS_KEYS) == (None, None, None)


@pytest.mark.asyncio
async def test_a_listed_installs_catalog_carries_its_runtime_sdk_and_interface(published: MemoryRedis) -> None:
    body = _body(await deploy_api.list_bundles(project_id=None, tenant_id="acme", worker_id=None, principal=PLATFORM_ADMIN))
    catalogs = {b["bundle_id"]: b["catalog"] for b in body["bundles"]}
    assert tuple(catalogs["sales"][k] for k in PROCESS_KEYS) == ("node26", "0.1.1", 1)
    assert tuple(catalogs["crm"][k] for k in PROCESS_KEYS) == ("python3.14", None, None)
    assert tuple(catalogs["notes"][k] for k in PROCESS_KEYS) == (None, None, None)


def _reads(tenant: str) -> Dict[str, Any]:
    return {
        "bundles": lambda: deploy_api.list_bundles(None, tenant, None, principal=PLATFORM_ADMIN),
        "packages": lambda: deploy_api.list_packages(tenant_id=tenant, principal=PLATFORM_ADMIN),
        "namespaces": lambda: deploy_api.list_namespaces(tenant_id=tenant, principal=PLATFORM_ADMIN),
        "status": lambda: deploy_api.get_deploy_status("sales", job_id=None, tenant_id=tenant, principal=PLATFORM_ADMIN),
        "history": lambda: deploy_api.get_bundle_history("sales", tenant_id=tenant, principal=PLATFORM_ADMIN),
    }


@pytest.mark.parametrize("read", ["bundles", "packages", "namespaces", "status", "history"])
@pytest.mark.parametrize("known_asleep", [True, False])
async def test_a_read_of_a_sleeping_tenant_says_how_to_wake_it(
        published: MemoryRedis, monkeypatch: pytest.MonkeyPatch, read: str, known_asleep: bool) -> None:
    """In the asleep set, or answered ASLEEP because it fell asleep since: never a 500, a 404 or a shorter list."""
    from fastapi import HTTPException

    from motet.core.distributed import tenant_valkey_sleep as sleep

    if known_asleep:
        monkeypatch.setattr(sleep, "asleep_tenants", lambda: frozenset({"acme"}))
    else:
        def asleep(*args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("ASLEEP tenant 'acme''s Valkey is going to sleep")

        for name in ("get", "smembers", "zrange", "hgetall"):
            monkeypatch.setattr(published, name, asleep)
    with pytest.raises(HTTPException) as refused:
        await _reads("acme")[read]()
    assert refused.value.status_code == 409
    assert "motet seats ensure acme" in str(refused.value.detail)


@pytest.mark.parametrize("read", ["bundles", "packages", "namespaces", "status", "history"])
async def test_a_tenants_own_read_wakes_it_and_is_not_refused(
        published: MemoryRedis, monkeypatch: pytest.MonkeyPatch, read: str) -> None:
    from motet.core.distributed import tenant_valkey_sleep as sleep

    monkeypatch.setattr(sleep, "asleep_tenants", lambda: frozenset({"acme"}))
    with sleep.waking("acme"):
        assert (await _reads("acme")[read]()).status_code == 200

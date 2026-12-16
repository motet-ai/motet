"""
Motet - Stored-data migration 0029 Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Plan reports and changes nothing. Apply pins each tenant's copy of the
    platform's playwright and google_workspace to the version it runs (its
    tools and scope unchanged), removes the platform's shared install so a
    new tenant is not given them (its packages stay, still offered), and
    undeploys the operator's workflow
    bundles; a tenant's own install of another publisher's package of the
    same name is left alone. A second run finds everything current. It
    runs in the contract phase.

Dependencies:
    - pytest
    - motet.core.data_migrations.m0029_mcp_default_installs_retired: the module under test
    - tests.fixtures.memory_redis: the store

Usage:
    pytest tests/unit/core/data_migrations/test_m0029_mcp_default_installs_retired.py -q
"""

from __future__ import annotations

from typing import List

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.bundle_registry_ops import ensure_shared_installs
from motet.core.data_migrations import m0029_mcp_default_installs_retired as m
from motet.core.data_migrations.base import PHASE_CONTRACT
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _publish(redis: MemoryRedis, owner: str, name: str, kind: str = "mcp") -> None:
    registry.publish_package(redis, owner=owner, name=name, bundle_version="v1", artifact_bytes=None,
                             catalog={"type": kind, "namespace": name.split("-")[0]}, mode=registry.MODE_HOT,
                             available_to=["*"])


@pytest.fixture
def redis() -> MemoryRedis:
    store = MemoryRedis()
    store.sadd("motet:tenant:index", "acme", "globex")  # the tenants the installs below are for
    for name in ("playwright", "google_workspace"):
        _publish(store, "platform", name)
        registry.install_package(store, tenant_id="platform", publisher="platform", name=name, bundle_version="v1",
                                 shared=True, follow="latest")
        registry.install_package(store, tenant_id="acme", publisher="platform", name=name, bundle_version="v1",
                                 follow="latest")
    _publish(store, "platform", "playwright-workflows", kind="app")
    registry.install_package(store, tenant_id="platform", publisher="platform", name="playwright-workflows",
                             bundle_version="v1", shared=True, follow="latest")
    _publish(store, "vendor", "google_workspace")
    registry.install_package(store, tenant_id="globex", publisher="vendor", name="google_workspace",
                             bundle_version="v1")
    return store


def test_plan_reports_and_changes_nothing(redis: MemoryRedis) -> None:
    undone: List[str] = []
    rows = m.retire(redis, apply=False, undeploy=undone.append)
    assert {r["key"]: r["status"] for r in rows} == {
        "acme/playwright": "would_pin", "platform/playwright": "would_unshare",
        "acme/google_workspace": "would_pin", "globex/google_workspace": "current",
        "platform/google_workspace": "would_unshare",
        "*/playwright-workflows": "would_undeploy", "*/google-workspace-workflows": "current"}
    assert undone == [] and registry.get_install(redis, "acme", "playwright").follow == "latest"


def test_apply_pins_the_copies_unshares_the_defaults_and_undeploys_the_workflows(redis: MemoryRedis) -> None:
    undone: List[str] = []

    def undeploy(bundle_id: str) -> str:  # core.undeploy_bundle's registry effect
        undone.append(bundle_id)
        registry.remove_install(redis, "platform", bundle_id)
        return "success"

    rows = m.retire(redis, apply=True, undeploy=undeploy)
    assert undone == ["playwright-workflows"]
    acme = registry.get_install(redis, "acme", "playwright")
    assert (acme.follow, acme.bundle_version, acme.tools_off, acme.instance) == ("pin", "v1", [], {})
    assert registry.get_install(redis, "platform", "playwright") is None
    assert registry.list_versions(redis, "platform", "playwright") == ["v1"]  # still offered to install
    assert registry.get_install(redis, "globex", "google_workspace").publisher == "vendor"
    assert ensure_shared_installs(redis, "initech") == []  # a new tenant is not given them
    assert all(r["status"] == "current" for r in m.retire(redis, apply=True, undeploy=lambda b: "x")
               if not r["key"].startswith("*/")) and rows


def test_it_runs_in_the_contract_phase_after_0028() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [mig.id for mig in REGISTRY]
    assert m.MIGRATION.phase == PHASE_CONTRACT and ids.index(m.MIGRATION_ID) == ids.index("0028_instruction_index") + 1

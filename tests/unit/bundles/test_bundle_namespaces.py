"""
Motet - Bundle Namespace Ownership Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A namespace belongs to the publisher that first publishes in it: no
    other publisher publishes in a namespace the platform or a publisher
    for other tenants holds, and a publish for other tenants needs a
    namespace no one else uses. A tenant's private namespace is its own:
    another tenant may use the same one privately. Names are unique across
    a namespace, at publish and at install, and an install is refused where
    the tenant uses the namespace for another publisher's bundle, read from
    the publisher's copy when the tenant's copy is missing. The
    namespaces a tenant's installs use are listed with their bundles. An
    ``mcp`` bundle's server id belongs to one namespace: no second server
    takes it, it may not be another namespace, and a namespace that is
    another's server id is not claimed.

Dependencies:
    - motet.core.bundles.namespaces: the checks
    - motet.core.bundles.bundle_registry: publishing and installing records
    - tests.fixtures.memory_redis: the registry's working store

Usage:
    pytest tests/unit/bundles/test_bundle_namespaces.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.deploy_models import BundleDeployError
from motet.core.bundles.namespaces import (
    namespace_holders,
    namespace_install_conflict,
    namespaces_of_tenant,
    refuse_namespace_claim,
)
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _catalog(namespace: str, kind: str = "tools", **names: List[str]) -> Dict[str, Any]:
    return {"type": kind, "namespace": namespace, **names}


def _publish(redis: MemoryRedis, publisher: str, name: str, catalog: Dict[str, Any],
             available_to: List[str]) -> None:
    registry.publish_package(redis, owner=publisher, name=name, bundle_version=f"{name}-v1", artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=available_to)


@pytest.fixture
def redis() -> MemoryRedis:
    return MemoryRedis()


def test_the_first_publisher_holds_a_namespace_it_publishes_for_others(redis: MemoryRedis) -> None:
    _publish(redis, "vendor", "sales-tools", _catalog("sales", commands=["sales.lookup"]), ["*"])
    holders = namespace_holders(redis, "sales")
    assert list(holders) == ["vendor"] and holders["vendor"].shared
    with pytest.raises(BundleDeployError, match="namespace 'sales' belongs to 'vendor'") as refused:
        refuse_namespace_claim(redis, bundle_id="sales-skills", publisher="acme",
                               catalog=_catalog("sales", "skills"), available_to=["acme"])
    assert refused.value.details["held_by"] == ["vendor"]
    # The holder publishes more bundles in it.
    refuse_namespace_claim(redis, bundle_id="sales", publisher="vendor", catalog=_catalog("sales", "app"),
                           available_to=["*"])


def test_a_tenants_private_namespace_is_its_own(redis: MemoryRedis) -> None:
    _publish(redis, "acme", "sales-tools", _catalog("sales", commands=["sales.lookup"]), ["acme"])
    assert not namespace_holders(redis, "sales")["acme"].shared
    # Another tenant uses the same namespace privately.
    refuse_namespace_claim(redis, bundle_id="sales-tools", publisher="globex",
                           catalog=_catalog("sales", commands=["sales.lookup"]), available_to=["globex"])
    # Nobody else publishes in it for other tenants.
    with pytest.raises(BundleDeployError, match="belongs to 'acme'"):
        refuse_namespace_claim(redis, bundle_id="sales-tools", publisher="vendor",
                               catalog=_catalog("sales"), available_to=["*"])


def test_names_are_unique_across_a_namespace_at_publish(redis: MemoryRedis) -> None:
    _publish(redis, "acme", "sales-tools", _catalog("sales", commands=["sales.lookup"]), ["acme"])
    with pytest.raises(BundleDeployError, match="names are unique across namespace 'sales'.*sales.lookup"):
        refuse_namespace_claim(redis, bundle_id="sales-data", publisher="acme",
                               catalog=_catalog("sales", tools=["sales.lookup"]), available_to=["acme"])
    # A new version of the same bundle may keep its names.
    refuse_namespace_claim(redis, bundle_id="sales-tools", publisher="acme",
                           catalog=_catalog("sales", commands=["sales.lookup"]), available_to=["acme"])


def test_an_install_into_a_tenant_that_uses_the_namespace_otherwise_is_refused(redis: MemoryRedis) -> None:
    _publish(redis, "acme", "sales-tools", _catalog("sales", commands=["sales.lookup"]), ["acme"])
    registry.install_package(redis, tenant_id="acme", publisher="acme", name="sales-tools",
                             bundle_version="sales-tools-v1")
    why = namespace_install_conflict(redis, "acme", bundle_id="sales", publisher="platform",
                                     catalog=_catalog("sales", "app"))
    assert "already uses namespace 'sales' for bundle 'sales-tools' from 'acme'" in why
    clash = namespace_install_conflict(redis, "acme", bundle_id="sales-data", publisher="acme",
                                       catalog=_catalog("sales", tools=["sales.lookup"]))
    assert "declares sales.lookup" in clash
    assert namespace_install_conflict(redis, "acme", bundle_id="sales", publisher="acme",
                                      catalog=_catalog("sales", "app", agents=["sales.assistant"])) == ""
    assert namespace_install_conflict(redis, "globex", bundle_id="sales", publisher="platform",
                                      catalog=_catalog("sales", "app")) == ""


def test_an_install_whose_tenant_copy_is_missing_is_checked_from_the_publishers_copy(redis: MemoryRedis) -> None:
    _publish(redis, "vendor", "sales-tools", _catalog("sales", commands=["sales.lookup"]), ["acme"])
    registry.install_package(redis, tenant_id="acme", publisher="vendor", name="sales-tools",
                             bundle_version="sales-tools-v1")
    assert registry.delete_package(redis, "acme", "sales-tools", "sales-tools-v1")
    assert registry.get_package(redis, "acme", "sales-tools", "sales-tools-v1") is None

    why = namespace_install_conflict(redis, "acme", bundle_id="sales", publisher="platform",
                                     catalog=_catalog("sales", "app"))
    assert "already uses namespace 'sales' for bundle 'sales-tools' from 'vendor'" in why


def test_a_tenants_namespaces_are_listed_with_their_bundles(redis: MemoryRedis) -> None:
    _publish(redis, "acme", "sales-tools", _catalog("sales", commands=["sales.lookup"]), ["acme"])
    _publish(redis, "acme", "sales", _catalog("sales", "app", agents=["sales.assistant"]), ["acme"])
    for name in ("sales-tools", "sales"):
        registry.install_package(redis, tenant_id="acme", publisher="acme", name=name, bundle_version=f"{name}-v1")
    [row] = namespaces_of_tenant(redis, "acme")
    assert row["namespace"] == "sales" and row["publishers"] == ["acme"]
    assert sorted((b["bundle_id"], b["type"]) for b in row["bundles"]) == [("sales", "app"), ("sales-tools", "tools")]


def _claim(redis: MemoryRedis, publisher: str, name: str, catalog: Dict[str, Any]) -> None:
    refuse_namespace_claim(redis, bundle_id=name, publisher=publisher, catalog=catalog, available_to=["*"])


def test_a_server_id_belongs_to_one_namespace(redis: MemoryRedis) -> None:
    # Namespace sales holds server sales_crm; the platform publishes it again freely.
    _publish(redis, "platform", "sales_crm", _catalog("sales", "mcp"), ["*"])
    _claim(redis, "platform", "sales_crm", _catalog("sales", "mcp"))

    # Another publisher's server with the same id, in its own namespace: refused.
    with pytest.raises(BundleDeployError, match="server id 'sales_crm' is the server of 'platform'"):
        _claim(redis, "globex", "sales_crm", _catalog("sales_crm", "mcp"))
    # A namespace that is already another namespace's server id is not claimed, whatever the type.
    with pytest.raises(BundleDeployError, match="namespace 'sales_crm' is the id of the MCP server"):
        _claim(redis, "globex", "crm-tools", _catalog("sales_crm", "tools", commands=["sales_crm.find"]))


def test_a_server_id_that_is_another_namespace_is_refused(redis: MemoryRedis) -> None:
    _publish(redis, "acme", "crm-tools", _catalog("sales_crm", "tools", commands=["sales_crm.find"]), ["acme"])

    with pytest.raises(BundleDeployError, match="server id 'sales_crm' is namespace 'sales_crm'"):
        _claim(redis, "platform", "sales_crm", _catalog("sales", "mcp"))
    # A server named after its own namespace is that namespace's.
    _claim(redis, "platform", "sales", _catalog("sales", "mcp"))

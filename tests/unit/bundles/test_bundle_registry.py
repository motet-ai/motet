"""
Motet - Bundle Registry Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    A registry per owner: a package version is published into its
    publisher's registry with its bytes in the artifact store, an install
    copies it into the installing tenant's registry and names the version
    that runs, two tenants run different versions of one bundle, a tenant
    that has not installed a bundle has no row for it, bytes that do not
    match the record are refused, and versions nothing names are removed.
    Two publishers may each have a name; a tenant holds one install per
    name; a withdrawn version leaves its publisher's registry and is not
    published or installed again.

Dependencies:
    - motet.core.bundles.bundle_registry: the registry under test
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/bundles/test_bundle_registry.py -q

Notes:
    - The artifact store is ``tests.fixtures.bundle_installs.MemoryPackageStore``:
      bytes by tenant and artifact id, so a read under another tenant finds
      nothing, as the real store's does.
"""

from __future__ import annotations

from typing import Optional

import pytest

from motet.core.bundles import bundle_registry as registry
from tests.fixtures.bundle_installs import MemoryPackageStore as _Store
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def redis() -> MemoryRedis:
    client = MemoryRedis()
    client.sadd("motet:tenant:index", "acme", "globex")  # the tenants the installs below are for
    return client


@pytest.fixture()
def store() -> _Store:
    return _Store()


def _publish(redis: MemoryRedis, store: _Store, version: str, data: bytes, *, owner: str = "platform",
             manifest_version: str = "1.0.0", catalog: Optional[dict] = None) -> registry.PackageRecord:
    return registry.publish_package(
        redis, owner=owner, name="sales", bundle_version=version, artifact_bytes=data,
        manifest_version=manifest_version, catalog=catalog or {"commands": ["sales.lookup"]},
        published_by="op", store=store,
    )


def test_a_package_is_published_into_its_owners_registry_with_its_bytes_in_the_store(redis, store) -> None:
    record = _publish(redis, store, "v1", b"package-one")
    assert record.publisher == "platform" and record.artifact_bytes == 11 and record.manifest_version == "1.0.0"
    assert store.kinds[record.artifact_id] == "bundle_package"
    assert redis.exists("platform:bundle_registry:pkg:sales:v1")
    assert registry.list_versions(redis, "platform", "sales") == ["v1"]
    assert registry.fetch_package_bytes(redis, "platform", "sales", "v1", store=store) == b"package-one"
    # Nothing expires: a registry keeps what it names.
    assert redis.ttl("platform:bundle_registry:pkg:sales:v1") == -1
    # Publishing the same bytes again keeps the stored object.
    again = _publish(redis, store, "v1", b"package-one")
    assert again.artifact_id == record.artifact_id and store.count == 1


def test_two_tenants_install_different_versions_and_a_third_sees_nothing(redis, store) -> None:
    redis.sadd("motet:tenant:index", "acme", "globex")  # install owners are tenants
    _publish(redis, store, "v1", b"one", manifest_version="1.0.0")
    _publish(redis, store, "v2", b"two", manifest_version="1.1.0")
    registry.install_package(redis, tenant_id="ACME", publisher="platform", name="sales", bundle_version="v1",
                             installed_by="ann", store=store)
    registry.install_package(redis, tenant_id="globex", publisher="platform", name="sales", bundle_version="v2",
                             targeting={"worker_ids": ["core_w1"], "tenant_ids": ["globex"]}, installed_by="bob",
                             store=store)

    acme, globex = registry.get_install(redis, "acme", "sales"), registry.get_install(redis, "globex", "sales")
    assert (acme.bundle_version, acme.manifest_version, acme.publisher) == ("v1", "1.0.0", "platform")
    assert (globex.bundle_version, globex.manifest_version) == ("v2", "1.1.0")
    # The tenants an install is for are not kept on it: the registry it is in says so.
    assert globex.targeting == {"worker_ids": ["core_w1"]}
    # Each tenant reads its own copy, under its own key.
    assert registry.fetch_package_bytes(redis, "acme", "sales", "v1", store=store) == b"one"
    assert registry.fetch_package_bytes(redis, "globex", "sales", "v2", store=store) == b"two"
    assert registry.get_package(redis, "acme", "sales", "v2") is None
    # A tenant that did not install it has nothing.
    assert registry.list_installs(redis, "initech") == []
    assert not [k for k in redis.scan_iter("initech:*")]
    # The platform finds who runs what.
    assert registry.installed_tenants(redis, "sales") == {"acme": "v1", "globex": "v2"}
    assert registry.registry_owners(redis) == ["acme", "globex"]
    # A tenant that is gone but still named in the index is no one's holder: a publish writes nothing for it.
    redis.srem("motet:tenant:index", "globex")
    assert registry.installed_tenants(redis, "sales") == {"acme": "v1"}


def test_an_upgrade_and_a_rollback_change_the_install_and_are_recorded(redis, store) -> None:
    _publish(redis, store, "v1", b"one")
    _publish(redis, store, "v2", b"two")
    for version in ("v1", "v2", "v1"):
        registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales",
                                 bundle_version=version, installed_by="ann", store=store)
    assert registry.get_install(redis, "acme", "sales").bundle_version == "v1"
    events = [(e["event"], e["bundle_version"], e["by"]) for e in registry.history(redis, "acme", "sales")]
    assert events == [("install", "v1", "ann"), ("upgrade", "v2", "ann"), ("upgrade", "v1", "ann")]
    # Both versions stay: a rollback needs the one it goes back to.
    assert registry.list_versions(redis, "acme", "sales") == ["v1", "v2"]


def test_bytes_that_are_not_what_was_published_are_refused(redis, store) -> None:
    record = _publish(redis, store, "v1", b"published")
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1",
                             store=store)
    copy = registry.get_package(redis, "acme", "sales", "v1")
    assert copy.artifact_id != record.artifact_id and copy.artifact_sha256 == record.artifact_sha256
    store.objects[("acme", copy.artifact_id)] = b"something else"
    with pytest.raises(registry.BundleRegistryError, match="not what was published") as refused:
        registry.fetch_package_bytes(redis, "acme", "sales", "v1", store=store)
    assert refused.value.details["expected_sha256"] == record.artifact_sha256
    # Bytes that are gone are reported as missing, not as a mismatch.
    del store.objects[("acme", copy.artifact_id)]
    assert registry.fetch_package_bytes(redis, "acme", "sales", "v1", store=store) is None


def test_an_install_of_a_version_the_publisher_does_not_have_is_refused(redis, store) -> None:
    with pytest.raises(registry.BundleRegistryError, match="has no package"):
        registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales",
                                 bundle_version="v9", store=store)
    assert registry.get_install(redis, "acme", "sales") is None


def test_versions_nothing_names_are_removed_with_their_bytes(redis, store, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_BUNDLE_ARTIFACT_RETENTION", "2")
    for index in range(1, 6):
        _publish(redis, store, f"v{index}", f"bytes-{index}".encode())
        registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales",
                                 bundle_version=f"v{index}", store=store)
    # The installed version and the two before it.
    assert registry.list_versions(redis, "acme", "sales") == ["v3", "v4", "v5"]
    assert sorted(data for (tenant, _), data in store.objects.items() if tenant == "acme") == [
        b"bytes-3", b"bytes-4", b"bytes-5"]
    # The publisher's registry is its own: nothing there was collected by the tenant's installs.
    assert registry.list_versions(redis, "platform", "sales") == ["v1", "v2", "v3", "v4", "v5"]


def test_an_uninstall_removes_the_tenants_rows_and_bytes_and_keeps_the_history(redis, store) -> None:
    _publish(redis, store, "v1", b"one")
    for tenant in ("acme", "globex"):
        registry.install_package(redis, tenant_id=tenant, publisher="platform", name="sales",
                                 bundle_version="v1", store=store)

    assert registry.remove_install(redis, "acme", "sales", removed_by="ann", store=store) is True
    assert registry.get_install(redis, "acme", "sales") is None and registry.list_installs(redis, "acme") == []
    assert not [key for key in store.objects if key[0] == "acme"]
    assert [e["event"] for e in registry.history(redis, "acme", "sales")] == ["install", "uninstall"]
    # The other tenant and the publisher keep theirs.
    assert registry.installed_tenants(redis, "sales") == {"globex": "v1"}
    assert registry.fetch_package_bytes(redis, "globex", "sales", "v1", store=store) == b"one"
    assert registry.fetch_package_bytes(redis, "platform", "sales", "v1", store=store) == b"one"
    assert registry.remove_install(redis, "acme", "sales", store=store) is False


def test_a_catalog_completed_after_the_first_load_reaches_later_installs(redis, store) -> None:
    _publish(redis, store, "v1", b"one", catalog={"commands": ["sales.lookup"]})
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1",
                             store=store)
    registry.update_package_catalog(redis, "platform", "sales", "v1",
                                    {"commands": ["sales.lookup"], "hosted_descriptors": {"commands": [{"name": "x"}]}})
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1",
                             store=store)
    copy = registry.get_package(redis, "acme", "sales", "v1")
    assert copy.catalog["hosted_descriptors"] == {"commands": [{"name": "x"}]}
    assert store.count == 2  # the publisher's bytes and the tenant's copy; the reinstall stored nothing


def test_a_hot_install_has_a_record_and_no_bytes(redis, store) -> None:
    record = registry.publish_package(
        redis, owner="platform", name="sales", bundle_version="h1", artifact_bytes=None, mode=registry.MODE_HOT,
        source_fingerprint="hot:/app/bundles/sales", store=store)
    assert record.artifact_id == "" and store.count == 0
    install = registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales",
                                       bundle_version="h1", store=store)
    assert install.mode == registry.MODE_HOT
    assert registry.fetch_package_bytes(redis, "acme", "sales", "h1", store=store) is None


def test_a_worker_that_serves_several_owners_holds_one_version_of_a_name(redis, store) -> None:
    redis.sadd("motet:tenant:index", "acme", "globex")  # install owners are tenants
    _publish(redis, store, "v1", b"one")
    _publish(redis, store, "v2", b"two")
    registry.install_package(redis, tenant_id="platform", publisher="platform", name="sales", bundle_version="v1",
                             shared=True, store=store)
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1",
                             store=store)
    registry.install_package(redis, tenant_id="globex", publisher="platform", name="sales", bundle_version="v2",
                             shared=True, store=store)
    found = registry.installs_for(redis, registry.registry_owners(redis))
    assert [(owner, install.bundle_version) for owner, install in found] == [("platform", "v1"), ("acme", "v1")]
    # Only the platform's install can be shared with every tenant.
    assert registry.get_install(redis, "platform", "sales").shared is True
    assert registry.get_install(redis, "globex", "sales").shared is False


def test_names_that_would_break_a_key_are_refused(redis, store) -> None:
    for name in ("", "a:b"):
        with pytest.raises(registry.BundleRegistryError):
            registry.install_key("acme", name)


def test_two_publishers_each_have_a_sales_and_a_tenant_holds_one_install_per_name(redis, store) -> None:
    _publish(redis, store, "p1", b"platform-one")
    _publish(redis, store, "a1", b"acme-one", owner="acme", manifest_version="0.1.0")
    assert registry.publishers(redis) == ["platform", "acme"]
    assert registry.get_package(redis, "acme", "sales", "a1").publisher == "acme"
    assert registry.get_package(redis, "platform", "sales", "a1") is None
    # acme runs its own; installing it is no copy (the package is already in its registry).
    registry.install_package(redis, tenant_id="acme", publisher="acme", name="sales", bundle_version="a1", store=store)
    assert store.count == 2 and registry.get_install(redis, "acme", "sales").publisher == "acme"
    # The platform's sales is refused while acme runs its own, by name.
    with pytest.raises(registry.BundleRegistryError,
                       match="'acme' runs 'sales' from 'acme'; uninstall it before installing 'platform'") as refused:
        registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="p1", store=store)
    assert refused.value.details["held_publisher"] == "acme"
    # globex takes the platform's; the index says whose each runs.
    registry.install_package(redis, tenant_id="globex", publisher="platform", name="sales", bundle_version="p1", store=store)
    assert registry.installed_publishers(redis, "sales") == {"acme": "acme", "globex": "platform"}
    assert registry.installed_tenants(redis, "sales") == {"acme": "a1", "globex": "p1"}
    # A catalog write for one publisher's version does not touch the other's copy under the same version string.
    _publish(redis, store, "a1", b"platform-a1")
    registry.update_package_catalog(redis, "acme", "sales", "a1", {"commands": ["x"]}, publisher="platform")
    assert registry.get_package(redis, "acme", "sales", "a1").catalog == {"commands": ["sales.lookup"]}
    # An uninstall clears the tenant's line in both indexes.
    registry.remove_install(redis, "acme", "sales", store=store)
    assert registry.installed_publishers(redis, "sales") == {"globex": "platform"}


def test_available_to_names_who_may_install_and_a_star_opens_it(redis, store) -> None:
    record = registry.publish_package(redis, owner="acme", name="sales", bundle_version="a1", artifact_bytes=b"one",
                                      available_to=["Globex"], store=store)
    assert record.available_to == ["globex"]
    assert record.available_for("globex") and record.available_for("acme") and not record.available_for("initech")
    record = registry.publish_package(redis, owner="acme", name="sales", bundle_version="a1", artifact_bytes=b"one",
                                      available_to=["*"], store=store)
    assert record.available_to == [] and record.available_for("initech")


def test_a_withdrawn_version_leaves_the_registry_and_is_not_published_or_installed_again(redis, store) -> None:
    record = _publish(redis, store, "v1", b"one", manifest_version="1.0.0")
    _publish(redis, store, "v2", b"two", manifest_version="1.1.0")
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1", store=store)
    entry = registry.withdraw_package(redis, publisher="platform", name="sales", bundle_version="v1", reason="CVE", by="ops",
                                      store=store)
    assert (entry["reason"], entry["by"], entry["manifest_version"]) == ("CVE", "ops", "1.0.0")
    assert registry.get_package(redis, "platform", "sales", "v1") is None
    assert ("platform", record.artifact_id) not in store.objects
    assert registry.list_versions(redis, "platform", "sales") == ["v2"]
    assert registry.is_withdrawn(redis, "platform", "sales", "v1") and not registry.is_withdrawn(redis, "platform", "sales", "v2")
    assert list(registry.withdrawn(redis, "platform", "sales")) == ["v1"]
    # acme keeps its copy and is told.
    assert registry.mark_install_withdrawn(redis, "acme", "sales", reason="CVE", by="ops").status == "withdrawn"
    assert registry.fetch_package_bytes(redis, "acme", "sales", "v1", store=store) == b"one"
    last = registry.history(redis, "acme", "sales")[-1]
    assert (last["event"], last["reason"], last["bundle_version"]) == ("withdrawn", "CVE", "v1")
    with pytest.raises(registry.BundleRegistryError, match="withdrew 'sales' at 'v1'"):
        registry.install_package(redis, tenant_id="globex", publisher="platform", name="sales", bundle_version="v1", store=store)
    with pytest.raises(registry.BundleRegistryError, match="cannot be published again"):
        _publish(redis, store, "v1", b"one")
    with pytest.raises(registry.BundleRegistryError, match="has no package"):
        registry.withdraw_package(redis, publisher="platform", name="sales", bundle_version="v9", store=store)
    # The withdrawal is the publisher's: acme's own v1 is another package.
    assert not registry.is_withdrawn(redis, "acme", "sales", "v1")


def test_install_owners_are_only_the_tenants_that_exist() -> None:
    """An owner whose tenant is gone stays in the install set; passes over owners never visit it."""
    from motet.core.distributed.tenant_keys import product_key

    redis = MemoryRedis()
    redis.sadd(product_key(registry.INSTALL_INDEX_TENANTS), "platform", "acme", "gone")
    redis.sadd(product_key("tenant:index"), "acme")
    assert registry.registry_owners(redis) == ["platform", "acme"]

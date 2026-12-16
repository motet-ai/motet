"""
Motet - Package Dependencies Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What a package's ``depends_on`` means for an organization's installs
    (``motet.core.bundles.dependencies``) and the listings that show it: a
    package whose dependency the organization does not run is marked with
    ``missing_dependencies``; an installed package's dependents are found,
    and a split product's two halves, which name each other, are one
    removal set; an install's plan adds each missing package from the
    dependent's publisher, else the one publisher that offers it, at the
    newest version offered, tools before apps, and refuses an MCP server
    (it needs a review) or a name two publishers offer. An uninstall that
    would leave a dependent is refused, naming it, before anything
    changes; with ``with_dependents`` the dependents go first, for the
    same owners. An install whose dependency the organization does not
    run is refused, naming what would be installed, and with
    ``with_dependencies`` installs it first; one that cannot come with it
    (an MCP server) installs nothing. A rollback to a version whose
    dependency is gone is refused. A publish installs anyway and reports
    and warns what is missing. A new version records the version of each
    dependency its publisher held (``depends_on_versions``), and an
    install of a stored version keeps that record.

Dependencies:
    - motet.core.bundles.dependencies: the readers under test
    - motet.core.bundles.deploy, deploy_models: publish, the commands' data
    - motet.core.bundles.bundle_registry, registry_views: the registries and the listing
    - tests.unit.bundles.test_deploy_installs: the deploy stack fixture (registries in memory, a simulated fleet)

Usage:
    pytest tests/unit/bundles/test_bundle_dependencies.py -q

Notes:
    - Packages are published through ``publish_bundle`` with a catalog given
      directly: every package here is an app package (no image build), so
      only names, types and ``depends_on`` matter.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import deploy as deploy_mod
from motet.core.bundles import deploy_models
from motet.core.bundles import dependencies as deps
from motet.core.bundles import registry_views as views
from tests.unit.bundles.test_deploy_installs import _PLATFORM, _package
from tests.unit.bundles.test_deploy_installs import stack as _deploy_stack

# The deploy stack fixture, under the name the tests take.
stack = _deploy_stack


def _publish(stack: Any, name: str, version: str, tenants: List[str], *, type_: str = "app",
             depends_on: Optional[List[str]] = None, publisher: str = "", namespace: str = "shop",
             manifest_version: str = "1.0.0", available_to: Optional[List[str]] = None) -> Dict[str, Any]:
    """Publish package ``name`` (a catalog of ``type_`` in ``namespace`` with ``depends_on``)."""
    catalog: Dict[str, Any] = {"type": type_, "namespace": namespace, "depends_on": list(depends_on or [])}
    return deploy_mod.publish_bundle.__wrapped__(deploy_models.PublishBundleData(
        bundle_id=name, bundle_version=version, bundle_ref="ref", source_fingerprint=f"src-{name}",
        artifact_b64=base64.b64encode(_package(f"{name}-{version}")).decode(), manifest_version=manifest_version,
        targeting=deploy_models.BundleTargeting(tenant_ids=tenants) if tenants else None,
        catalog=catalog, publisher=publisher, available_to=list(available_to or []),
    ), _PLATFORM)


def _catalog(stack: Any, owner: str, name: str, version: str) -> Dict[str, Any]:
    return dict(registry.get_package(stack.redis, owner, name, version).catalog)


def test_a_package_whose_dependency_the_organization_does_not_run_is_listed_as_needing_it(stack) -> None:
    _publish(stack, "shop", "a1", ["acme"], depends_on=["shop-tools"])
    assert deps.missing_dependencies(stack.redis, "acme", _catalog(stack, "acme", "shop", "a1")) == ["shop-tools"]
    listed = {p["bundle_id"]: p for p in views.package_listing(stack.redis, "acme")}
    assert listed["shop"]["installed"]["missing_dependencies"] == ["shop-tools"]
    # Once it runs the dependency, nothing is missing.
    _publish(stack, "shop-tools", "t1", ["acme"], type_="tools", depends_on=["shop"])
    listed = {p["bundle_id"]: p for p in views.package_listing(stack.redis, "acme")}
    assert listed["shop"]["installed"]["missing_dependencies"] == []
    assert listed["shop-tools"]["installed"]["missing_dependencies"] == []
    # The platform's listing names no tenant, so it has no install to mark.
    assert {p["bundle_id"]: p for p in views.package_listing(stack.redis, None)}["shop"]["installed"] is None


def test_a_split_products_halves_are_each_others_dependents_and_one_removal_set(stack) -> None:
    _publish(stack, "shop", "a1", ["acme"], depends_on=["shop-tools"])
    _publish(stack, "shop-tools", "t1", ["acme"], type_="tools", depends_on=["shop"])
    _publish(stack, "report", "r1", ["acme"], depends_on=["shop"], namespace="report")
    assert deps.dependents(stack.redis, "acme", ["shop-tools"]) == ["shop"]
    assert deps.dependents(stack.redis, "acme", ["shop"]) == ["report", "shop-tools"]
    # Removing the tools takes the app that needs them and the package that needs the app; dependents first.
    assert deps.removal_set(stack.redis, "acme", "shop-tools") == ["report", "shop", "shop-tools"]
    assert deps.removal_set(stack.redis, "acme", "report") == ["report"]
    # Another organization's installs are its own.
    assert deps.dependents(stack.redis, "globex", ["shop"]) == []


def test_an_install_plan_adds_the_missing_closure_from_the_dependents_publisher_tools_first(stack) -> None:
    both = ["acme", "globex"]
    _publish(stack, "shop-tools", "t1", ["globex"], type_="tools", depends_on=["shop"], manifest_version="0.4.0",
             available_to=both)
    _publish(stack, "shop-tools", "t2", ["globex"], type_="tools", depends_on=["shop"], manifest_version="0.5.0",
             available_to=both)
    # A version only globex is offered is not acme's newest.
    _publish(stack, "shop-tools", "t3", ["globex"], type_="tools", depends_on=["shop"], manifest_version="0.6.0")
    _publish(stack, "shop-data", "d1", ["globex"], type_="skills", available_to=both)
    _publish(stack, "shop", "a1", ["globex"], depends_on=["shop-tools", "shop-data"], available_to=both)
    plan, problems = deps.dependency_plan(stack.redis, "acme", "shop", "platform", _catalog(stack, "platform", "shop", "a1"))
    assert problems == []
    # The newest version of each, tools before skills; the cycle back to shop is not planned.
    assert [(p.bundle_id, p.bundle_version, p.type, p.needed_by) for p in plan] == [
        ("shop-tools", "t2", "tools", ["shop"]), ("shop-data", "d1", "skills", ["shop"])]
    assert plan[0].label() == "shop-tools 0.5.0 from platform"
    assert plan[0].as_dict()["publisher"] == "platform"


def _store(stack: Any, owner: str, name: str, version: str, catalog: Dict[str, Any],
           available_to: Optional[List[str]] = None) -> None:
    """Write a package version into ``owner``'s registry without publishing it (no image, no install)."""
    registry.publish_package(stack.redis, owner=owner, name=name, bundle_version=version,
                             artifact_bytes=_package(f"{name}-{version}"), manifest_version="1.0.0",
                             bundle_ref="ref", source_fingerprint=f"src-{name}", catalog=catalog,
                             published_by="test", available_to=list(available_to or []))


def test_an_install_plan_refuses_an_mcp_server_and_a_name_no_one_or_two_publishers_offer(stack) -> None:
    _store(stack, "platform", "crm", "m1", {"type": "mcp", "namespace": "crm"})
    _store(stack, "vendor-a", "geo", "g1", {"type": "tools", "namespace": "vendor-a"})
    _store(stack, "vendor-b", "geo", "g1", {"type": "tools", "namespace": "vendor-b"})
    _publish(stack, "shop", "a1", ["globex"], depends_on=["crm", "nowhere", "geo"])
    plan, problems = deps.dependency_plan(stack.redis, "acme", "shop", "platform", _catalog(stack, "platform", "shop", "a1"))
    assert [p.bundle_id for p in plan] == ["crm"]
    assert problems == [
        "crm is an MCP server: add it from MCP servers first (it needs the organization's review)",
        "no publisher offers nowhere to acme",
        "geo is offered by vendor-a, vendor-b: install it first, naming the publisher",
    ]


def test_a_dependency_another_publisher_offers_alone_comes_from_it(stack) -> None:
    # A vendor tenant offers ``maps`` to acme; the platform's app depends on it.
    _store(stack, "vendor", "maps", "v1", {"type": "tools", "namespace": "vendor"}, available_to=["acme"])
    _publish(stack, "shop", "a1", ["globex"], depends_on=["maps"])
    plan, problems = deps.dependency_plan(stack.redis, "acme", "shop", "platform", _catalog(stack, "platform", "shop", "a1"))
    assert problems == [] and [(p.bundle_id, p.publisher) for p in plan] == [("maps", "vendor")]
    # globex is not offered it.
    _, problems = deps.dependency_plan(stack.redis, "globex", "shop", "platform", _catalog(stack, "platform", "shop", "a1"))
    assert problems == ["no publisher offers maps to globex"]


def _undeploy(name: str, tenants: List[str], *, with_dependents: bool = False) -> Dict[str, Any]:
    return deploy_mod.undeploy_bundle.__wrapped__(deploy_models.UndeployBundleData(
        bundle_id=name, tenant_ids=tenants, with_dependents=with_dependents), _PLATFORM)


def test_an_uninstall_that_would_leave_a_dependent_is_refused_before_anything_changes(stack) -> None:
    _publish(stack, "shop", "a1", ["acme", "globex"], depends_on=["shop-tools"])
    _publish(stack, "shop-tools", "t1", ["acme", "globex"], type_="tools", depends_on=["shop"])
    stack.fleet.notices.clear()
    with pytest.raises(deploy_models.BundleDeployError, match=r"other packages depend on it \(acme runs shop\)") as refused:
        _undeploy("shop-tools", ["acme"])
    assert refused.value.details == {"reason": deps.DEPENDENTS_INSTALLED, "bundle_id": "shop-tools",
                                     "dependents": {"acme": ["shop"]}}
    assert "Uninstall shop with it (with_dependents), or uninstall it first" in str(refused.value)
    assert registry.get_install(stack.redis, "acme", "shop-tools") is not None and stack.fleet.notices == []
    # For every owner it names each one's.
    with pytest.raises(deploy_models.BundleDeployError, match=r"acme runs shop; globex runs shop"):
        _undeploy("shop-tools", [])


def test_an_uninstall_with_its_dependents_removes_a_split_product_together(stack) -> None:
    _publish(stack, "shop", "a1", ["acme", "globex"], depends_on=["shop-tools"])
    _publish(stack, "shop-tools", "t1", ["acme", "globex"], type_="tools", depends_on=["shop"])
    _publish(stack, "report", "r1", ["acme"], depends_on=["shop"], namespace="report")
    result = _undeploy("shop-tools", ["acme"], with_dependents=True)
    assert result["deploy_status"] == "undeployed" and result["uninstalled_for"] == ["acme"]
    assert [(r["bundle_id"], r["uninstalled_for"]) for r in result["removed_with"]] == [
        ("report", ["acme"]), ("shop", ["acme"])]
    assert [i.name for i in registry.list_installs(stack.redis, "acme")] == []
    # globex keeps both.
    assert sorted(i.name for i in registry.list_installs(stack.redis, "globex")) == ["shop", "shop-tools"]


def test_an_uninstall_nothing_depends_on_is_unchanged(stack) -> None:
    _publish(stack, "shop", "a1", ["acme"], depends_on=["shop-tools"])
    result = _undeploy("shop", ["acme"])
    assert result["deploy_status"] == "undeployed" and "removed_with" not in result


def _install(name: str, tenant: str, *, with_dependencies: bool = False, version: str = "") -> Dict[str, Any]:
    return deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(
        bundle_id=name, bundle_version=version, tenant_ids=[tenant], with_dependencies=with_dependencies), _PLATFORM)


def _split_product_for_globex(stack: Any) -> None:
    """shop and shop-tools, each naming the other, installed for globex and offered to acme too."""
    both = ["acme", "globex"]
    _publish(stack, "shop-tools", "t1", ["globex"], type_="tools", depends_on=["shop"], manifest_version="0.5.0",
             available_to=both)
    _publish(stack, "shop", "a1", ["globex"], depends_on=["shop-tools"], available_to=both)


def test_an_install_whose_dependency_the_organization_does_not_run_is_refused_naming_what_would_come(stack) -> None:
    _split_product_for_globex(stack)
    with pytest.raises(deploy_models.BundleDeployError) as refused:
        _install("shop", "acme")
    assert str(refused.value) == ("Bundle 'shop' is not installed: it depends on shop-tools, which acme does not run. "
                                  "Install it with it (with_dependencies), which would install shop-tools 0.5.0 from "
                                  "platform")
    details = refused.value.details
    assert details["reason"] == deps.DEPENDENCIES_MISSING and details["problems"] == []
    assert [m["bundle_id"] for m in details["missing"]["acme"]] == ["shop-tools"]
    assert registry.list_installs(stack.redis, "acme") == []


def test_an_install_with_its_dependencies_installs_a_split_product_together(stack) -> None:
    _split_product_for_globex(stack)
    result = _install("shop", "acme", with_dependencies=True)
    assert result["deploy_status"] == "complete" and result["installed_for"] == ["acme"]
    assert [(d["bundle_id"], d["bundle_version"], d["tenant_ids"]) for d in result["dependencies_installed"]] == [
        ("shop-tools", "t1", ["acme"])]
    assert sorted(i.name for i in registry.list_installs(stack.redis, "acme")) == ["shop", "shop-tools"]
    listed = {p["bundle_id"]: p for p in views.package_listing(stack.redis, "acme")}
    assert listed["shop"]["installed"]["missing_dependencies"] == []
    # Nothing is missing now, so a plain install of either is not refused.
    assert _install("shop-tools", "acme")["deploy_status"] == "complete"


def test_an_install_with_a_dependency_that_cannot_come_with_it_installs_nothing(stack) -> None:
    _store(stack, "platform", "crm", "m1", {"type": "mcp", "namespace": "crm"})
    _publish(stack, "shop", "a1", ["globex"], depends_on=["crm"], available_to=["acme", "globex"])
    with pytest.raises(deploy_models.BundleDeployError, match="crm is an MCP server: add it from MCP servers first"):
        _install("shop", "acme", with_dependencies=True)
    assert registry.list_installs(stack.redis, "acme") == []


def test_a_rollback_to_a_version_whose_dependency_is_gone_is_refused(stack) -> None:
    _publish(stack, "shop", "a1", ["acme"], depends_on=["shop-tools"])
    _publish(stack, "shop-tools", "t1", ["acme"], type_="tools")
    _publish(stack, "shop", "a2", ["acme"])  # a2 no longer needs the tools
    _undeploy("shop-tools", ["acme"])
    with pytest.raises(deploy_models.BundleDeployError,
                       match=r"not rolled back to 1.0.0: that version depends on packages not installed "
                             r"\(acme does not run shop-tools\)"):
        deploy_mod.rollback_bundle.__wrapped__(
            deploy_models.RollbackBundleData(bundle_id="shop", bundle_version="a1", tenant_ids=["acme"]), _PLATFORM)
    assert registry.get_install(stack.redis, "acme", "shop").bundle_version == "a2"


def test_a_publish_installs_without_its_dependency_and_says_what_is_missing(stack) -> None:
    warnings: List[str] = []
    stack.motet.add_warning = warnings.append
    result = _publish(stack, "shop", "a1", ["acme"], depends_on=["shop-tools"])
    assert result["deploy_status"] == "complete" and result["missing_dependencies"] == {"acme": ["shop-tools"]}
    assert warnings == ["shop depends on packages not installed where it was installed (acme does not run "
                        "shop-tools); install them (deploy install --with-deps) or publish them for those "
                        "organizations"]
    # Publishing the other half closes the gap and says nothing.
    warnings.clear()
    result = _publish(stack, "shop-tools", "t1", ["acme"], type_="tools", depends_on=["shop"])
    assert result["missing_dependencies"] == {} and warnings == []


def test_a_new_version_records_what_its_publisher_held_of_each_dependency(stack) -> None:
    _publish(stack, "shop-tools", "t1", [], type_="tools", depends_on=["shop"], manifest_version="0.4.0")
    _publish(stack, "shop-tools", "t2", ["acme"], type_="tools", depends_on=["shop"], manifest_version="0.5.0")
    _publish(stack, "shop", "a1", [], depends_on=["shop-tools", "geo"])
    recorded = _catalog(stack, "platform", "shop", "a1")[deps.DEPENDS_ON_VERSIONS]
    # The platform runs t1 (its shared install), so that is what it held; it holds no geo at all.
    assert recorded == {
        "shop-tools": {"publisher": "platform", "bundle_version": "t1", "manifest_version": "0.4.0"},
        "geo": {"publisher": "", "bundle_version": "", "manifest_version": ""},
    }
    listed = {p["bundle_id"]: p for p in views.package_listing(stack.redis, "acme")}
    assert listed["shop"]["versions"][0]["depends_on_versions"] == recorded
    # Publishing the same content again (a re-deploy of an unchanged tree) keeps the record, though the platform
    # runs t2 now.
    _publish(stack, "shop-tools", "t2", [], type_="tools", depends_on=["shop"], manifest_version="0.5.0")
    _publish(stack, "shop", "a1", ["initech"], depends_on=["shop-tools", "geo"])
    assert _catalog(stack, "platform", "shop", "a1")[deps.DEPENDS_ON_VERSIONS] == recorded
    assert _catalog(stack, "initech", "shop", "a1")[deps.DEPENDS_ON_VERSIONS] == recorded


def test_a_version_with_no_dependencies_records_none(stack) -> None:
    _publish(stack, "solo", "s1", ["acme"])
    assert _catalog(stack, "platform", "solo", "s1")[deps.DEPENDS_ON_VERSIONS] == {}

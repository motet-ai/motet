"""
Motet - What a package's depends_on means for an organization's installs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A package's manifest ``depends_on`` names the packages its code, agents
    and handlers reach (the catalog's ``depends_on``). An organization runs
    a package when its registry holds an install of the name; the platform's
    shared installs are copied into each organization's registry, so one
    install read per name answers it. This module is the one place install,
    removal, the listings and publish read the dependencies:

    - ``missing_dependencies``: the names a version depends on that the
      organization does not run;
    - ``dependents``: the organization's installed packages that name one
      of the given packages, outside them;
    - ``removal_set``: a package and every installed package that depends
      on it, directly or through another, dependents first: what an
      uninstall with ``with_dependents`` removes. A split product's ``app``
      and ``tools`` packages name each other, so either one's set is both;
    - ``dependency_plan``: what an install with ``with_dependencies`` adds:
      each missing package, and the ones those depend on, with the
      publisher and version it would come from, in install order (``tools``,
      ``mcp`` and ``skills`` before ``app``, by name within a type), or the
      reasons it cannot be planned;
    - ``depends_on_versions``: what a new version records at publish
      (catalog ``depends_on_versions``), the version of each dependency its
      publisher's registry holds. A version published before it was
      recorded has no key. Nothing compares the versions yet.

    A dependency is named by slug only. It resolves to the dependent's own
    publisher when that publisher offers the name to the organization (a
    namespace has one publisher, so a product's own packages always do),
    else to the one publisher that offers it; two publishers offering it
    is a reason the plan refuses. The version is that publisher's newest
    one offered to the organization; a withdrawn version has left the
    registry, so it is never picked. ``newest_offered`` and
    ``offering_publishers`` are the one answer to which version a publisher
    offers and which publishers offer a name; an install that names no
    publisher resolves it with them too, and an install that names no
    version takes ``newest_offered``.

Dependencies:
    - motet.core.bundles.bundle_registry: installs, package versions and publishers
    - motet.core.bundles.seat_settings: ``installed_catalog``, the catalog of the version an organization runs
    - motet_sdk.bundle_types: a catalog's declared type, the type names

Usage:
    from motet.core.bundles import dependencies as deps

    deps.missing_dependencies(redis_client, "acme", catalog)        # ["app-builder-tools"]
    deps.dependents(redis_client, "acme", ["app-builder-tools"])     # ["app-builder"]
    deps.removal_set(redis_client, "acme", "app-builder-tools")      # ["app-builder", "app-builder-tools"]
    plan, problems = deps.dependency_plan(redis_client, "acme", "app-builder", "platform", catalog)
    [p.as_dict() for p in plan]   # [{"bundle_id": "app-builder-tools", "publisher": "platform", ...}]
    deps.depends_on_versions(redis_client, "platform", catalog)
    # {"app-builder-tools": {"publisher": "platform", "bundle_version": "9c1e…", "manifest_version": "0.5.0"}}

Notes:
    - Every function reads; none writes. Install and removal check before
      they change anything, so a refusal leaves the registries as they were.
    - The checks are not under a lock: two admins acting at once can each
      pass. The listings' ``missing_dependencies`` shows any gap left.
    - ``publish_bundle`` installs without these checks (it warns); only an
      admin's install, rollback and uninstall refuse.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from motet_sdk.bundle_types import TYPE_APP, TYPE_MCP, TYPE_SKILLS, TYPE_TOOLS, declared_type

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.seat_settings import installed_catalog

# The catalog key a new version records its dependencies' versions under.
DEPENDS_ON_VERSIONS = "depends_on_versions"

# Refusal reasons, in a BundleDeployError's details.
DEPENDENCIES_MISSING = "dependencies_missing"
DEPENDENTS_INSTALLED = "dependents_installed"

# Install order: packages that register commands, tools, servers and skills before the app packages that use them.
_INSTALL_RANK = {TYPE_TOOLS: 0, TYPE_MCP: 1, TYPE_SKILLS: 2, TYPE_APP: 3}


def declared(catalog: Optional[Dict[str, Any]]) -> List[str]:
    """A version's ``depends_on`` names, lower case, once each, in order."""
    raw = (catalog or {}).get("depends_on") if isinstance(catalog, dict) else None
    out: List[str] = []
    for entry in raw if isinstance(raw, (list, tuple)) else []:
        name = str(entry or "").strip().lower()
        if name and name not in out:
            out.append(name)
    return out


def runs(redis_client: Any, tenant: str, name: str) -> bool:
    """Whether ``tenant``'s registry holds an install of ``name`` (its own, or a shared one copied to it)."""
    return registry.get_install(redis_client, tenant, name) is not None


def missing_dependencies(redis_client: Any, tenant: str, catalog: Optional[Dict[str, Any]], *,
                         also: Iterable[str] = ()) -> List[str]:
    """The names ``catalog``'s version depends on that ``tenant`` does not run; ``also`` counts as run."""
    present = {str(n).strip().lower() for n in also}
    return [name for name in declared(catalog) if name not in present and not runs(redis_client, tenant, name)]


def dependents(redis_client: Any, tenant: str, bundle_ids: Iterable[str]) -> List[str]:
    """``tenant``'s installed packages, outside ``bundle_ids``, whose installed version names one of them; by name."""
    leaving = {str(b).strip().lower() for b in bundle_ids}
    found: List[str] = []
    for install in registry.list_installs(redis_client, tenant):
        if install.name in leaving:
            continue
        _install, catalog = installed_catalog(redis_client, tenant, install.name)
        if leaving.intersection(declared(catalog)):
            found.append(install.name)
    return sorted(found)


def removal_set(redis_client: Any, tenant: str, bundle_id: str) -> List[str]:
    """``bundle_id`` and every installed package of ``tenant`` that depends on it, directly or not; dependents first."""
    order = [bundle_id]
    while True:
        more = [name for name in dependents(redis_client, tenant, order) if name not in order]
        if not more:
            break
        order.extend(more)
    # The packages found last depend on the earlier ones: they go first, the one asked for last.
    return list(reversed(order))


@dataclass
class PlannedInstall:
    """One missing dependency an install with ``with_dependencies`` adds."""

    bundle_id: str
    publisher: str
    bundle_version: str
    manifest_version: str
    type: str
    needed_by: List[str] = field(default_factory=list)
    catalog: Dict[str, Any] = field(default_factory=dict, repr=False)

    def as_dict(self) -> Dict[str, Any]:
        """The plan entry as a refusal's details and a result carry it."""
        return {"bundle_id": self.bundle_id, "publisher": self.publisher, "bundle_version": self.bundle_version,
                "manifest_version": self.manifest_version, "type": self.type, "needed_by": list(self.needed_by)}

    def label(self) -> str:
        """``name version from publisher`` for a message."""
        version = self.manifest_version or self.bundle_version[:12]
        return f"{self.bundle_id} {version} from {self.publisher}".replace("  ", " ")


def newest_offered(redis_client: Any, publisher: str, name: str, tenants: Iterable[str], *,
                   hot: bool = False) -> Optional[Any]:
    """``publisher``'s newest stored version of ``name`` that every one of ``tenants`` may install, or None.

    A hot-deployed version (no stored package) counts only with ``hot``:
    an install that names no version takes it, a dependency never does.
    """
    owners = list(tenants)
    modes = (registry.MODE_ARTIFACT, registry.MODE_HOT) if hot else (registry.MODE_ARTIFACT,)
    for bundle_version in reversed(registry.list_versions(redis_client, publisher, name)):
        package = registry.get_package(redis_client, publisher, name, bundle_version)
        if package is not None and package.publisher == publisher and package.mode in modes \
                and all(package.available_for(t) for t in owners):
            return package
    return None


def offering_publishers(redis_client: Any, name: str, tenants: Iterable[str]) -> List[Tuple[str, Any]]:
    """Each publisher that offers ``name`` to every one of ``tenants``, with its newest version they may install."""
    owners = list(tenants)
    return [(publisher, found) for publisher in registry.publishers(redis_client)
            for found in [newest_offered(redis_client, publisher, name, owners)] if found is not None]


def _resolve(redis_client: Any, tenant: str, name: str, preferred: str) -> Tuple[Optional[Any], str]:
    """The package version a dependency installs from (the preferred publisher's, else the one offering
    publisher's), or None and why not."""
    package = newest_offered(redis_client, preferred, name, [tenant]) if preferred else None
    if package is not None:
        return package, ""
    offering = offering_publishers(redis_client, name, [tenant])
    if len(offering) == 1:
        return offering[0][1], ""
    if not offering:
        return None, f"no publisher offers {name} to {tenant}"
    return None, f"{name} is offered by {', '.join(p for p, _ in offering)}: install it first, naming the publisher"


def dependency_plan(redis_client: Any, tenant: str, bundle_id: str, publisher: str,
                    catalog: Optional[Dict[str, Any]]) -> Tuple[List[PlannedInstall], List[str]]:
    """What installing ``bundle_id`` (``catalog``'s version) for ``tenant`` would add, in install order, and the
    reasons any of it cannot be planned (empty when it can)."""
    tenant = registry.normalize_owner(tenant)
    planned: Dict[str, PlannedInstall] = {}
    problems: List[str] = []
    queue: List[Tuple[str, str, str]] = [(name, bundle_id, publisher)
                                         for name in missing_dependencies(redis_client, tenant, catalog,
                                                                          also=[bundle_id])]
    while queue:
        name, needed_by, preferred = queue.pop(0)
        if name in planned:
            if needed_by not in planned[name].needed_by:
                planned[name].needed_by.append(needed_by)
            continue
        package, why = _resolve(redis_client, tenant, name, preferred)
        if package is None:
            problems.append(why)
            continue
        found = dict(package.catalog or {})
        entry = PlannedInstall(bundle_id=name, publisher=package.publisher, bundle_version=package.bundle_version,
                               manifest_version=package.manifest_version, type=declared_type(found),
                               needed_by=[needed_by], catalog=found)
        planned[name] = entry
        if entry.type == TYPE_MCP:
            problems.append(f"{name} is an MCP server: add it from MCP servers first (it needs the organization's "
                            "review)")
        for more in missing_dependencies(redis_client, tenant, found, also=[bundle_id, *planned]):
            queue.append((more, name, package.publisher))
    order = sorted(planned.values(), key=lambda p: (_INSTALL_RANK.get(p.type, len(_INSTALL_RANK)), p.bundle_id))
    return order, problems


def depends_on_versions(redis_client: Any, publisher: str, catalog: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """For each name ``catalog``'s version depends on: the version ``publisher``'s registry holds of it (its install
    of the name, else its newest stored version), with empty fields when it holds none."""
    owner = registry.normalize_owner(publisher)
    out: Dict[str, Dict[str, str]] = {}
    for name in declared(catalog):
        held = {"publisher": "", "bundle_version": "", "manifest_version": ""}
        install = registry.get_install(redis_client, owner, name)
        if install is not None:
            held = {"publisher": install.publisher, "bundle_version": install.bundle_version,
                    "manifest_version": install.manifest_version}
        else:
            newest = registry.latest_version(redis_client, owner, name)
            package = registry.get_package(redis_client, owner, name, newest) if newest else None
            if package is not None:
                held = {"publisher": package.publisher, "bundle_version": package.bundle_version,
                        "manifest_version": package.manifest_version}
        out[name] = held
    return out


__all__ = [
    "DEPENDENCIES_MISSING", "DEPENDENTS_INSTALLED", "DEPENDS_ON_VERSIONS", "PlannedInstall", "declared", "dependency_plan",
    "dependents", "depends_on_versions", "missing_dependencies", "newest_offered", "offering_publishers", "removal_set", "runs",
]

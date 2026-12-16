"""
Motet - Bundle Namespaces

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Who owns a namespace, and the checks publish and install make. A
    bundle's manifest names the namespace its names live under; one
    publisher's bundles share it. Ownership is read from what publishers
    have published (each publisher registry's newest version of each
    bundle, ``namespace_holders``), so the first publish claims it:

    - A namespace the platform publishes in, or a publisher publishes in for
      other tenants (``available_to`` names another tenant, or every
      tenant), is held across the stack: no other publisher may publish in
      it (``refuse_namespace_claim``).
    - A tenant's private namespace (bundles published for itself only) is
      the tenant's alone: another tenant may use the same namespace for its
      own private bundles, but no one may publish in it for others.
    - Names are unique across a namespace: a publish is refused when another
      of the publisher's bundles in the namespace declares one of its names.
    - An ``mcp`` bundle's server id belongs to one namespace: a publish is
      refused when another namespace could claim the id, and a namespace
      that is already another namespace's server id is not claimed
      (``server_id_conflict``).
    - An install is refused when the tenant already runs a bundle of another
      publisher in the namespace, or one of the same publisher that declares
      one of its names (``namespace_install_conflict``).

Dependencies:
    - motet.core.bundles.bundle_registry: publishers, their packages and a tenant's installs
    - motet.core.bundles.bundle_names: every name a catalog declares
    - motet.core.bundles.seat_settings: the catalog of the version a tenant's install runs
    - motet.core.distributed.tenant_keys: the platform's id

Usage:
    from motet.core.bundles.namespaces import namespace_holders, refuse_namespace_claim

    namespace_holders(redis, "sales")   # {"acme": NamespaceHolder(shared=False, bundles={...})}
    refuse_namespace_claim(redis, bundle_id="sales-tools", publisher="acme", catalog=catalog, available_to=["acme"])

Notes:
    - The check reads every publisher's registry; publish and install are
      rare, so nothing is cached.
    - ``namespaces_of_tenant`` is what the API and Manage list: each
      namespace the tenant's installs use, its publishers and bundles.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from motet.core.bundles.deploy_models import BundleDeployError
from motet_sdk.bundle_types import declared_namespace, declared_type


@dataclass
class NamespaceHolder:
    """One publisher's bundles in a namespace, and whether it holds the namespace across the stack."""

    publisher: str
    shared: bool = False
    bundles: Dict[str, Set[str]] = field(default_factory=dict)


def is_shared_publish(publisher: str, available_to: Iterable[str]) -> bool:
    """Whether a version is for tenants other than its publisher: the platform's, or one available to others."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    offered = [str(t) for t in available_to or []]
    return is_platform_tenant_id(publisher) or not offered or any(t != publisher for t in offered)


def _published(redis_client: Any) -> Iterator[Tuple[str, str, Any]]:
    """``(publisher, name, record)`` for each publisher's newest version of each of its bundles."""
    from motet.core.bundles import bundle_registry as registry

    for publisher in registry.publishers(redis_client):
        for name in registry.list_packages(redis_client, publisher):
            version = registry.latest_version(redis_client, publisher, name)
            record = registry.get_package(redis_client, publisher, name, version) if version else None
            if record is not None and record.publisher == publisher:
                yield publisher, name, record


def namespace_holders(redis_client: Any, namespace: str) -> Dict[str, NamespaceHolder]:
    """Each publisher with a bundle in ``namespace``: its bundles' names and whether it holds it for others."""
    from motet.core.bundles.bundle_names import catalog_names

    holders: Dict[str, NamespaceHolder] = {}
    for publisher, name, record in _published(redis_client):
        catalog = dict(record.catalog or {})
        if declared_namespace(catalog) != namespace:
            continue
        holder = holders.setdefault(publisher, NamespaceHolder(publisher=publisher))
        holder.shared = holder.shared or is_shared_publish(publisher, record.available_to)
        holder.bundles[name] = set(catalog_names(catalog))
    return holders


def server_id_conflict(redis_client: Any, *, bundle_id: str, publisher: str, catalog: Optional[Dict[str, Any]]) -> str:
    """Why the publish of ``catalog`` would make a server id ambiguous between namespaces, or "".

    An ``mcp`` bundle's server id is its name, under its namespace: the
    namespace itself or the namespace and ``_`` and more. Another namespace
    could claim the id when another publisher's or namespace's ``mcp``
    bundle already has it, or when the id is itself a namespace
    (``sales_crm`` in ``sales`` while namespace ``sales_crm`` exists). And
    a namespace may not be claimed when it is already the id of a server
    in another namespace.
    """
    from motet_sdk.bundle_types import TYPE_MCP

    namespace = _namespace(bundle_id, catalog)
    is_server = declared_type(catalog) == TYPE_MCP
    for other_publisher, name, record in _published(redis_client):
        other = dict(record.catalog or {})
        other_namespace = declared_namespace(other)
        other_server = declared_type(other) == TYPE_MCP
        if (other_publisher, name) == (publisher, bundle_id):
            continue
        if is_server and other_server and name == bundle_id:
            return (f"server id '{bundle_id}' is the server of '{other_publisher}' in namespace "
                    f"'{other_namespace}'")
        if is_server and bundle_id != namespace and other_namespace == bundle_id:
            return (f"server id '{bundle_id}' is namespace '{bundle_id}' (used by '{other_publisher}'); "
                    f"name the server '{namespace}' or '{namespace}_<something else>'")
        if other_server and name == namespace and other_namespace != namespace:
            return (f"namespace '{namespace}' is the id of the MCP server of '{other_publisher}' in namespace "
                    f"'{other_namespace}'; choose another namespace")
    return ""


def _namespace(bundle_id: str, catalog: Optional[Dict[str, Any]]) -> str:
    """The namespace ``catalog`` declares; raises when it declares none (lint refuses such a manifest)."""
    namespace = declared_namespace(catalog)
    if not namespace:
        raise BundleDeployError(f"Bundle '{bundle_id}' declares no namespace", details={"bundle_id": bundle_id})
    return namespace


def _installed_catalogs(redis_client: Any, tenant_id: str) -> Iterator[Tuple[Any, Dict[str, Any]]]:
    """Each of ``tenant_id``'s installs with the catalog of the version it runs ({} when no copy holds it).

    Reads ``seat_settings.installed_catalog``: the tenant's copy, else the
    publisher's, so an install whose tenant copy is missing still counts.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.seat_settings import installed_catalog

    for install in registry.list_installs(redis_client, tenant_id):
        _install, catalog = installed_catalog(redis_client, tenant_id, install.name)
        yield install, catalog if catalog is not None else {}


def _clash(names: Set[str], others: Dict[str, Set[str]], bundle_id: str) -> Dict[str, List[str]]:
    return {other: sorted(names & held) for other, held in others.items() if other != bundle_id and names & held}


def refuse_namespace_claim(
    redis_client: Any, *, bundle_id: str, publisher: str, catalog: Optional[Dict[str, Any]],
    available_to: Iterable[str],
) -> None:
    """Refuse a publish into a namespace another publisher holds, one that repeats a name of the namespace, or
    one that makes a server id ambiguous between namespaces (``server_id_conflict``)."""
    from motet.core.bundles.bundle_names import catalog_names

    namespace = _namespace(bundle_id, catalog)
    holders = namespace_holders(redis_client, namespace)
    others = {p: h for p, h in holders.items() if p != publisher}
    held = sorted(p for p, h in others.items() if h.shared)
    shared = is_shared_publish(publisher, available_to)
    if held or (shared and others):
        whom = held or sorted(others)
        raise BundleDeployError(
            f"Bundle '{bundle_id}' from '{publisher}' is refused: namespace '{namespace}' belongs to "
            f"{', '.join(repr(w) for w in whom)}; choose another namespace",
            details={"bundle_id": bundle_id, "publisher": publisher, "namespace": namespace, "held_by": whom},
        )
    ambiguous = server_id_conflict(redis_client, bundle_id=bundle_id, publisher=publisher, catalog=catalog)
    if ambiguous:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' from '{publisher}' is refused: {ambiguous}",
            details={"bundle_id": bundle_id, "publisher": publisher, "namespace": namespace},
        )
    own = holders.get(publisher)
    clash = _clash(set(catalog_names(catalog or {})), own.bundles if own else {}, bundle_id)
    if clash:
        detail = "; ".join(f"{other} declares {', '.join(names)}" for other, names in sorted(clash.items()))
        raise BundleDeployError(
            f"Bundle '{bundle_id}' is refused: names are unique across namespace '{namespace}' ({detail})",
            details={"bundle_id": bundle_id, "publisher": publisher, "namespace": namespace, "names": clash},
        )


def namespace_install_conflict(
    redis_client: Any, tenant_id: str, *, bundle_id: str, publisher: str, catalog: Optional[Dict[str, Any]],
) -> str:
    """Why ``tenant_id`` may not install ``publisher``'s ``bundle_id`` with ``catalog`` in its namespace, or ""."""
    from motet.core.bundles.bundle_names import catalog_names

    namespace = _namespace(bundle_id, catalog)
    names = set(catalog_names(catalog or {}))
    for install, other in _installed_catalogs(redis_client, tenant_id):
        if install.name == bundle_id or declared_namespace(other) != namespace:
            continue
        if install.publisher != publisher:
            return (f"tenant '{tenant_id}' already uses namespace '{namespace}' for bundle '{install.name}' "
                    f"from '{install.publisher}'")
        repeated = sorted(names & set(catalog_names(other)))
        if repeated:
            return (f"names are unique across namespace '{namespace}': bundle '{install.name}' in tenant "
                    f"'{tenant_id}' declares {', '.join(repeated)}")
    return ""


def refuse_namespace_installs(
    redis_client: Any, *, bundle_id: str, publisher: str, catalog: Optional[Dict[str, Any]], owners: Iterable[str],
) -> None:
    """Refuse an install for ``owners`` when one of them uses the namespace another way (``namespace_install_conflict``)."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    found: Dict[str, str] = {}
    for owner in owners:
        if is_platform_tenant_id(owner):
            continue
        why = namespace_install_conflict(redis_client, owner, bundle_id=bundle_id, publisher=publisher, catalog=catalog)
        if why:
            found[owner] = why
    if found:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' from '{publisher}' cannot be installed: {'; '.join(found.values())}",
            details={"bundle_id": bundle_id, "publisher": publisher, "namespace_conflicts": found},
        )


def namespaces_of_tenant(redis_client: Any, tenant_id: str) -> List[Dict[str, Any]]:
    """The namespaces ``tenant_id``'s installs use: each with its publishers and its bundles (name, type)."""
    out: Dict[str, Dict[str, Any]] = {}
    for install, catalog in _installed_catalogs(redis_client, tenant_id):
        namespace = declared_namespace(catalog)
        row = out.setdefault(namespace, {"namespace": namespace, "publishers": [], "bundles": []})
        if install.publisher not in row["publishers"]:
            row["publishers"].append(install.publisher)
        row["bundles"].append({"bundle_id": install.name, "type": declared_type(catalog),
                               "publisher": install.publisher, "bundle_version": install.bundle_version})
    return [out[k] for k in sorted(out)]


__all__ = [
    "NamespaceHolder",
    "is_shared_publish",
    "namespace_holders",
    "namespace_install_conflict",
    "namespaces_of_tenant",
    "refuse_namespace_claim",
    "server_id_conflict",
    "refuse_namespace_installs",
]

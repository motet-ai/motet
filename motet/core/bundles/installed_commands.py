"""
Motet - Installed Bundle Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The commands a tenant's installed bundles have, read from the bundle
    registry: the tenant's install of the bundle (its own, or the
    platform's shared one) and the content catalog of the version it runs.
    A process that does not hold a bundle builds one of its commands from
    here as a proxy (``motet.core.bundles.hosted_proxies``), which the
    router sends to the worker that runs the bundle: ``core.schedule``
    resolves a schedule's bundle target this way, and the schedule's fire
    rebuilds it the same way.

    A bundle's catalog carries the command and tool descriptors its
    describe produced at publish (``hosted_descriptors``); a bundle without
    code has none, so it has no commands here.

Dependencies:
    - motet.core.bundles.registry_views: the install and catalog a tenant sees
    - motet.core.bundles.hosted_proxies: the proxy class built from a descriptor
    - motet.core.bundles.hosting: the catalog key of a hosted bundle's descriptors

Usage:
    from motet.core.bundles.installed_commands import (
        installed_bundle_catalog, installed_command_descriptor, installed_command_proxy,
    )

    catalog = installed_bundle_catalog(redis, "examples", "background-thinker")  # None: not installed
    desc = installed_command_descriptor(redis, "examples", "background-thinker.reflect")
    proxy = installed_command_proxy("examples", "background-thinker.reflect")  # unregistered class, or None

Notes:
    - The install record is the authority for what a tenant runs; the
      function-discovery catalog is a search index over it, written by the
      deploy, so it is not read here.
    - An uninstalled bundle has no install record, so its commands are
      gone. An install whose version its publisher withdrew still runs
      that version, as its workers do.
    - Nothing is registered: the proxy class is built per call.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from motet.core.distributed.tenant_keys import normalize_tenant_id


def _redis(redis_client: Any) -> Any:
    if redis_client is not None:
        return redis_client
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client()


def installed_bundle_catalog(redis_client: Any, tenant_id: str, bundle_id: str) -> Optional[Dict[str, Any]]:
    """The catalog of the version of ``bundle_id`` that ``tenant_id`` runs, or None when it is not installed."""
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not str(bundle_id or "").strip():
        return None
    from motet.core.bundles import registry_views

    return registry_views.catalog(_redis(redis_client), bundle_id, tenant)


def command_descriptor_from_catalog(catalog: Dict[str, Any], command_type: str) -> Optional[Dict[str, Any]]:
    """``command_type``'s command descriptor in one version's catalog, or None when the version has no such command."""
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY

    for desc in catalog.get(HOSTED_DESCRIPTORS_KEY) or []:
        if isinstance(desc, dict) and desc.get("kind") == "command" and desc.get("name") == command_type:
            return dict(desc)
    return None


def installed_command_descriptor(redis_client: Any, tenant_id: str, command_type: str) -> Optional[Dict[str, Any]]:
    """``command_type``'s descriptor as ``tenant_id``'s install runs it, or None.

    None for a name no bundle the tenant installed serves (a ``core``
    name, an unknown one) or a command the serving version lacks.
    """
    from motet.core.bundles.bundle_names import serving_bundle

    bundle = serving_bundle(str(command_type or ""), tenant_id=normalize_tenant_id(tenant_id) or None)
    if not bundle:
        return None
    catalog = installed_bundle_catalog(redis_client, tenant_id, bundle)
    return command_descriptor_from_catalog(catalog, command_type) if catalog is not None else None


def installed_command_proxy(tenant_id: str, command_type: str, redis_client: Any = None) -> Optional[type]:
    """An unregistered proxy class for ``command_type`` as ``tenant_id``'s install runs it, or None."""
    desc = installed_command_descriptor(redis_client, tenant_id, command_type)
    if desc is None:
        return None
    from motet.core.bundles.hosted_proxies import proxy_command_class

    return proxy_command_class(desc)


__all__ = [
    "command_descriptor_from_catalog",
    "installed_bundle_catalog",
    "installed_command_descriptor",
    "installed_command_proxy",
]

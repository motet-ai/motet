"""
Motet - Bundle run_as Principals

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Which principals a bundle's code may act as. A bundle declares service
    principals under ``run_as`` in its ``manifest.yaml``; each is the bundle's
    namespace or a name under it (``app-builder``, ``app-builder/web``,
    ``app-builder/*``). ``motet.schedules.create(..., run_as=...)`` creates a
    schedule as one of them, and the runtime refuses any principal the
    manifest does not declare or that lies outside the bundle's namespace.

    ``installed_run_as`` reads, for an organization, the principals each
    installed bundle's version declares (from its catalog in the bundle
    registry), and ``principal_declared`` says whether a name is one of
    them: how an organization's Lockbox tells a service principal from any
    other name before it shares an entry with it.

    The namespace is the control: a principal under ``<namespace>/`` is never
    a user's or another publisher's, since one publisher owns the namespace,
    so a bundle cannot act as either, whatever its manifest says. The declaration is what a reviewer reads.

Dependencies:
    - fnmatch: ``*`` in a declared principal
    - motet.core.bundles.permissions.manifest_value: the bundle's manifest
      on this worker, cached until the file changes and dropped on unload

Usage:
    from motet.core.bundles.run_as import check_run_as, run_as_entry_error

    error = check_run_as("app-builder", "app-builder/web")   # None when allowed
    problem = run_as_entry_error("app-builder", "acme-user")  # lint: outside the namespace
    installed_run_as("acme")      # {"triage": DeclaredRunAs(namespace="triage", entries=("triage/bot",))}
    principal_declared("triage", installed_run_as("acme")["triage"], "triage/bot")   # True

Notes:
    - ``*`` matches within the declared entry only; a requested principal
      never contains one.
    - A bundle with no ``run_as`` in its manifest may act as no one but the
      caller.
    - The manifest is read from the worker's copy of the bundle through the
      same cache as its ``permissions`` block, so ``permissions.forget``
      drops both when the bundle is unloaded.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.bundles.permissions import manifest_value
from motet_sdk.bundle_types import declared_namespace

logger = structlog.get_logger(__name__)

MANIFEST_KEY = "run_as"


def in_namespace(namespace: str, principal: str) -> bool:
    """True when ``principal`` is the namespace itself or a name under ``<namespace>/``."""
    space = str(namespace or "").strip()
    name = str(principal or "").strip()
    if not space or not name:
        return False
    if name == space:
        return True
    prefix = f"{space}/"
    return name.startswith(prefix) and len(name) > len(prefix)


def run_as_entry_error(namespace: str, entry: Any) -> Optional[str]:
    """Why a manifest ``run_as`` entry of a bundle in ``namespace`` is not acceptable, or None when it is."""
    if not isinstance(entry, str) or not entry.strip():
        return "a run_as entry is a non-empty string"
    name = entry.strip()
    if name != entry or any(ch.isspace() for ch in name):
        return f"run_as entry {entry!r} contains whitespace"
    if not in_namespace(namespace, name):
        return (
            f"run_as entry {name!r} is outside the bundle's namespace: "
            f"use '{namespace}' or a name under '{namespace}/'"
        )
    if "*" in name.split("/", 1)[0]:
        return f"run_as entry {name!r} has a wildcard in the namespace"
    return None


def declared_entries(manifest: Any) -> List[Any]:
    """The ``run_as`` list of a parsed manifest (empty when absent)."""
    if not isinstance(manifest, dict):
        return []
    raw = manifest.get(MANIFEST_KEY)
    if raw is None:
        return []
    return list(raw) if isinstance(raw, (list, tuple)) else [raw]


def _run_as_of(bundle_id: str, manifest: Dict[str, Any]) -> Tuple[str, ...]:
    entries: List[str] = []
    namespace = declared_namespace(manifest)
    for entry in declared_entries(manifest):
        problem = run_as_entry_error(namespace, entry)
        if problem:
            logger.warning("bundle_run_as_entry_ignored", bundle_id=bundle_id, entry=repr(entry), reason=problem)
            continue
        entries.append(str(entry).strip())
    return tuple(entries)


def declared_run_as(bundle_id: str) -> Tuple[str, ...]:
    """The principals ``bundle_id``'s manifest on this worker declares, valid entries only."""
    return manifest_value(bundle_id, MANIFEST_KEY, _run_as_of, ())


def check_run_as(bundle_id: Optional[str], principal: str) -> Optional[str]:
    """Why ``bundle_id``'s code may not act as ``principal``, or None when it may."""
    name = str(principal or "").strip()
    bundle = str(bundle_id or "").strip()
    if not name:
        return "run_as needs a principal"
    if not bundle or bundle == "core":
        return "run_as is for a bundle's code; the code running here was not registered by one"
    if "*" in name or any(ch.isspace() for ch in name):
        return f"run_as principal {name!r} is not a principal name"
    from motet.core.bundles.permissions import declared as declared_permissions

    namespace = declared_permissions(bundle).namespace
    if not namespace:
        return f"bundle '{bundle}' is not on this worker, so it may act as no one"
    if not in_namespace(namespace, name):
        return (
            f"bundle '{bundle}' may not act as {name!r}: a bundle acts only as its namespace "
            f"'{namespace}' or a principal under '{namespace}/'"
        )
    declared = declared_run_as(bundle)
    if not any(fnmatchcase(name, entry) for entry in declared):
        return (
            f"bundle '{bundle}' does not declare {name!r} under run_as in its manifest"
        )
    return None


@dataclass(frozen=True)
class DeclaredRunAs:
    """The principals one installed bundle version declares: its namespace and its valid ``run_as`` entries."""

    namespace: str
    entries: Tuple[str, ...]


def installed_run_as(tenant_id: str, *, redis: Any = None) -> Dict[str, DeclaredRunAs]:
    """What each bundle ``tenant_id`` installed declares under ``run_as``, from its installed version's catalog.

    Bundles that declare none are left out. Raises when the bundle
    registry cannot be read: no caller treats an outage as "nothing is
    declared".
    """
    from motet.core.bundles import bundle_registry as registry

    if redis is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis = get_sync_redis_client("bundle_run_as")
    found: Dict[str, DeclaredRunAs] = {}
    for install in registry.list_installs(redis, tenant_id):
        record = registry.get_package(redis, tenant_id, install.name, install.bundle_version)
        catalog = dict(record.catalog or {}) if record is not None else {}
        namespace = declared_namespace(catalog)
        entries = tuple(str(e).strip() for e in declared_entries(catalog) if not run_as_entry_error(namespace, e))
        if entries:
            found[install.name] = DeclaredRunAs(namespace=namespace, entries=entries)
    return found


def principal_declared(bundle_id: str, declared: DeclaredRunAs, principal: str) -> bool:
    """Whether ``principal`` is a name ``declared`` (one installed bundle's ``run_as``) covers."""
    name = str(principal or "").strip()
    if not name or "*" in name or any(ch.isspace() for ch in name) or not bundle_id:
        return False
    if not in_namespace(declared.namespace, name):
        return False
    return any(fnmatchcase(name, entry) for entry in declared.entries)

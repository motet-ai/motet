"""
Motet - Event handlers: a tenant's handlers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    An installed handler is one event handler (``@motet.on``) of a bundle
    the tenant has installed, with the id ``{bundle}:{handler}``: its
    durable interest in event kinds for that tenant. The tenant's handlers
    are derived, never stored: the tenant's installs (``bundle_registry``) name the
    package versions it runs, and each package's catalog carries its
    handlers (``catalog["handlers"]``: kinds, ``where``, ``batch``,
    ``window_seconds``, ``run_as``, ``concurrency``, the event model), its
    ``permissions`` (``events``: what it may observe, in which scope), its
    ``depends_on`` and its ``run_as`` list. A dependency's declared events
    come from its own package catalog (``events.publishes``). The derived
    list is cached per tenant until the tenant's registry generation moves.

    What is stored is the control of each handler: paused or active,
    and when the platform first saw it (events older than that never reach
    it), in ``{T}:handlers:control``, one field per handler,
    written through the change log so it survives a Valkey loss. An
    upgrade keeps the id, so it keeps its control and its dead letter. A
    handler that leaves the tenant (its bundle uninstalled, or a version
    that drops it) has ``removed_at`` set in its control by the match pass
    (``delivery.sweep_removed``); a handler that comes back has it cleared.

    A handler whose kinds its manifest does not cover with ``events:
    observe``, whose ``run_as`` is not in the manifest's list (or outside
    the bundle's namespace), or that names another bundle's events without
    depending on it, is left out and logged (``event_handler_refused``);
    lint refuses all three before publish.

Dependencies:
    - motet.core.bundles.bundle_registry: installs and package catalogs
    - motet.core.records.change_log: the durable control field
    - motet_sdk.permissions: the observe policy

Usage:
    from motet.core.event_handlers.installed import tenant_handlers, set_paused
    subs = tenant_handlers(redis, "acme")
    set_paused(redis, "acme", "shop:review", True, by="admin-1")

Notes:
    - A shared platform install (one every tenant sees) has no installed
      handlers: a bundle's handlers run only for the tenants that install it.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

import structlog
from pydantic import BaseModel, Field

from motet.core.bundles.hosting import catalog_is_hosted
from motet.core.event_handlers import keys
from motet.core.utils.redis_decode import redis_text
from motet_sdk.bundle_types import declared_namespace

logger = structlog.get_logger(__name__)

# The control fields a removed handler carries; a handler that comes back drops them.
REMOVAL_FIELDS = ("removed_at", "delivery_dropped_at")

# {tenant: (registry generation, handlers)}
_cache: Dict[str, Tuple[str, List["InstalledHandler"]]] = {}


class InstalledHandler(BaseModel):
    """One bundle event handler as one tenant has it installed."""

    id: str = Field(..., description="The handler id: {bundle}:{handler}")
    tenant_id: str = Field(..., description="The tenant the handler belongs to")
    bundle_id: str = Field(..., description="The bundle that declares the handler")
    namespace: str = Field("", description="The namespace of the bundle: its events and kinds")
    handler: str = Field(..., description="The handler's name (its function name)")
    kinds: List[str] = Field(default_factory=list, description="The event kinds it receives (globs within a namespace)")
    where: Dict[str, Any] = Field(default_factory=dict, description="Field conditions evaluated before anything wakes")
    batch: int = Field(10, description="The most events one invocation receives")
    window_seconds: float = Field(0.0, description="How long the oldest waiting event waits for a fuller batch")
    run_as: str = Field("", description="The principal the handler runs as (one of the manifest's run_as)")
    concurrency: int = Field(1, description="How many batches may be in flight at once")
    event_model: str = Field("MotetEvent", description="The model the handler's EventBatch carries")
    scope: str = Field("own", description="The bundle's observe scope: own or tenant")
    dependencies: List[str] = Field(default_factory=list,
                                    description="The namespaces of the bundles it depends on")
    declared: Dict[str, List[str]] = Field(default_factory=dict,
                                           description="The event kinds each dependency namespace's bundles declare")
    schemas: Dict[str, Any] = Field(default_factory=dict,
                                    description="Declared event kind -> its JSON schema, for validation on delivery")
    bundle_version: str = Field("", description="The installed package version")
    publisher: str = Field("", description="The tenant that published the bundle")
    hosted: bool = Field(False, description="The bundle runs in its own bundle seat")


def _declared_kinds(catalog: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    events = ((catalog.get("permissions") or {}).get("events") or {}) if isinstance(catalog, dict) else {}
    kinds, schemas = [], {}
    for entry in events.get("publishes") or []:
        if isinstance(entry, dict) and entry.get("kind"):
            kinds.append(str(entry["kind"]))
            if isinstance(entry.get("schema"), dict):
                schemas[str(entry["kind"])] = entry["schema"]
    return kinds, schemas


def handlers_of(
    tenant_id: str, bundle_id: str, catalog: Dict[str, Any], *, bundle_version: str = "", publisher: str = "",
    dependency_catalogs: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[InstalledHandler]:
    """The handlers one installed package version declares for ``tenant_id``."""
    from motet_sdk.event_matching import handler_problems
    from motet_sdk.permissions import parse_permissions

    handlers = catalog.get("handlers") if isinstance(catalog, dict) else None
    if not handlers:
        return []
    events_block = (catalog.get("permissions") or {}).get("events") or {}
    namespace = declared_namespace(catalog)
    declared_perms, _ = parse_permissions({"depends_on": list(catalog.get("depends_on") or []),
                                           "namespace": namespace, "permissions": {"events": {
        "publish": bool(events_block.get("publish")),
        "observe": list(events_block.get("observe") or []),
        "observe_scope": events_block.get("observe_scope") or "own",
    }}})
    # Events are keyed by namespace: each dependency bundle's declared kinds count under its namespace.
    declared: Dict[str, List[str]] = {}
    schemas: Dict[str, Any] = {}
    for dep in catalog.get("depends_on") or []:
        dep_catalog = (dependency_catalogs or {}).get(str(dep))
        if dep_catalog is None:
            continue
        dep_namespace = declared_namespace(dep_catalog)
        if not dep_namespace:
            continue
        kinds, dep_schemas = _declared_kinds(dep_catalog)
        declared.setdefault(dep_namespace, []).extend(k for k in kinds if k not in declared[dep_namespace])
        for kind, schema in dep_schemas.items():
            schemas[kind if "." in kind else f"{dep_namespace}.{kind}"] = schema
    depends_on = sorted(declared)
    out: List[InstalledHandler] = []
    run_as_entries = [str(p) for p in catalog.get("run_as") or []]
    for raw in handlers:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        name = str(raw["name"]).split(".")[-1]
        kinds = [str(k) for k in raw.get("kinds") or [] if str(k or "").strip()]
        reasons = handler_problems(namespace, raw, permissions=declared_perms, run_as=run_as_entries,
                                   declared=declared)
        run_as = str(raw.get("run_as") or "").strip() or namespace
        if reasons:
            logger.warning("event_handler_refused", tenant_id=tenant_id, bundle_id=bundle_id, handler=name,
                           reasons=reasons)
            continue
        out.append(InstalledHandler(
            id=f"{bundle_id}:{name}", tenant_id=tenant_id, bundle_id=bundle_id, namespace=namespace, handler=name,
            kinds=kinds,
            where=dict(raw.get("where") or {}), batch=max(1, int(raw.get("batch") or 10)),
            window_seconds=max(0.0, float(raw.get("window_seconds") or 0.0)), run_as=run_as,
            concurrency=max(1, int(raw.get("concurrency") or 1)),
            event_model=str(raw.get("event_model") or "MotetEvent"),
            scope=declared_perms.events.observe_scope, dependencies=depends_on, declared=declared,
            schemas=schemas, bundle_version=bundle_version, publisher=publisher,
            hosted=catalog_is_hosted(catalog),
        ))
    return out


def _derive(redis: Any, tenant_id: str) -> List[InstalledHandler]:
    from motet.core.bundles import bundle_registry as registry

    installs = {i.name: i for i in registry.list_installs(redis, tenant_id)}
    catalogs: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
    for name, install in installs.items():
        record = registry.get_package(redis, tenant_id, name, install.bundle_version)
        if record is not None:
            catalogs[name] = (install, dict(record.catalog or {}))
    out: List[InstalledHandler] = []
    for name, (install, catalog) in sorted(catalogs.items()):
        if not catalog.get("handlers"):
            continue
        deps = {d: catalogs[d][1] for d in catalog.get("depends_on") or [] if d in catalogs}
        out.extend(handlers_of(tenant_id, name, catalog, bundle_version=install.bundle_version,
                                    publisher=install.publisher, dependency_catalogs=deps))
    return out


def tenant_handlers(redis: Any, tenant_id: str) -> List[InstalledHandler]:
    """The tenant's handlers, derived from its installs (cached until its registry generation moves)."""
    from motet.core.bundles.bundle_registry import generation

    gen = str(generation(redis, tenant_id) or "")
    cached = _cache.get(tenant_id)
    if cached is not None and cached[0] == gen:
        return list(cached[1])
    subs = _derive(redis, tenant_id)
    _cache[tenant_id] = (gen, subs)
    return list(subs)


def forget_cache() -> None:
    _cache.clear()


# --- control: paused, first seen ---


def controls(redis: Any, tenant_id: str) -> Dict[str, Dict[str, Any]]:
    """Every handler's control: ``{id: {"paused": bool, "first_seen_ms": int, ...}}``."""
    raw = redis.hgetall(keys.control_key(tenant_id)) or {}
    out: Dict[str, Dict[str, Any]] = {}
    for field, value in raw.items():
        try:
            parsed = json.loads(redis_text(value))
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, str):  # a value restored from the record is the JSON text once more
            try:
                parsed = json.loads(parsed)
            except ValueError:
                continue
        if isinstance(parsed, dict):
            out[redis_text(field)] = parsed
    return out


def _write_control(redis: Any, tenant_id: str, handler_id: str, control: Dict[str, Any]) -> None:
    from motet.core.records import change_log

    value = json.dumps(control, separators=(",", ":"), sort_keys=True)
    pipe = redis.pipeline()
    pipe.hset(keys.control_key(tenant_id), handler_id, value)
    change_log.put_field(pipe, tenant_id, keys.CONTROL_LOGICAL, handler_id, value, family=keys.CHANGE_FAMILY)
    pipe.execute()


def ensure_control(redis: Any, tenant_id: str, handler_id: str, known: Dict[str, Dict[str, Any]],
                   now_ms: Optional[int] = None) -> Dict[str, Any]:
    """The handler's control; written (first seen now) the first time the platform sees it."""
    control = known.get(handler_id)
    if control is not None and control.get("first_seen_ms") and not control.get("removed_at"):
        return control
    if control is not None and control.get("removed_at"):
        # Back after it left the tenant (a rollback, a reinstall): it keeps
        # its pause, counters and dead letter.
        logger.info("event_handler_returned", tenant_id=tenant_id, handler_id=handler_id,
                    removed_at=control.get("removed_at"))
        control = {k: v for k, v in control.items() if k not in REMOVAL_FIELDS}
    control = {"paused": False, "first_seen_ms": int(now_ms if now_ms is not None else time.time() * 1000),
               **(control or {})}
    if not control.get("first_seen_ms"):
        control["first_seen_ms"] = int(time.time() * 1000)
    _write_control(redis, tenant_id, handler_id, control)
    known[handler_id] = control
    return control


def mark_removed(redis: Any, tenant_id: str, handler_id: str, control: Dict[str, Any], *,
                 now: float, **fields: Any) -> Dict[str, Any]:
    """Record in the handler's control that it left the tenant at ``now`` (and any other removal fields)."""
    control = {**control, "removed_at": float(control.get("removed_at") or now), **fields}
    _write_control(redis, tenant_id, handler_id, control)
    return control


def forget_control(redis: Any, tenant_id: str, handler_id: str) -> None:
    """Delete the handler's control, in Valkey and the change log."""
    from motet.core.records import change_log

    pipe = redis.pipeline()
    pipe.hdel(keys.control_key(tenant_id), handler_id)
    change_log.delete(pipe, tenant_id, keys.CONTROL_LOGICAL, family=keys.CHANGE_FAMILY, member=handler_id,
                      kind=change_log.KIND_FIELD)
    pipe.execute()


def set_paused(redis: Any, tenant_id: str, handler_id: str, paused: bool, *, by: str = "") -> Dict[str, Any]:
    """Pause or resume a handler; its events wait in its queue while it is paused."""
    known = controls(redis, tenant_id)
    control = dict(known.get(handler_id) or {"first_seen_ms": int(time.time() * 1000)})
    control.update({"paused": bool(paused), "changed_at": time.time(), "changed_by": by})
    _write_control(redis, tenant_id, handler_id, control)
    logger.info("event_handler_paused" if paused else "event_handler_resumed", tenant_id=tenant_id,
                handler_id=handler_id, by=by)
    return control


__all__ = [
    "InstalledHandler",
    "controls",
    "REMOVAL_FIELDS",
    "ensure_control",
    "forget_cache",
    "forget_control",
    "mark_removed",
    "set_paused",
    "handlers_of",
    "tenant_handlers",
]

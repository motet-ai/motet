"""
Motet SDK - Event publish rules: tenant, namespace, provenance

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    The tenant an event published through ``motet.events.publish`` /
    ``motet.publish_event`` goes out as. A command publishes as its own
    tenant: an event that names no tenant is given the command's, and an
    event that names another tenant is refused with ``PermissionError``.
    The event bus picks the channel (``{tenant}:events:channel``) from the
    event's ``tenant_id``, so this is what keeps one tenant's code off
    another tenant's channel on a worker that serves several tenants.

    The bus reads ``tenant_id`` from the event's ``data`` mapping, or from
    the event itself when it has no ``data``. Both places are checked, and
    the command's tenant is written where the bus reads it.

    A bundle publishes only in its own namespace (``namespaced_kind``): a
    kind without a dot is the bundle's own (``order_placed`` goes out as
    ``shop.order_placed``), and a dotted kind outside ``{bundle}.*``
    (``core.*``, ``webhook.*``, another bundle's) is refused with
    ``PermissionError``, as is a kind ending in a lifecycle suffix
    (``_started``, ``_completed``, ``_failed``): those are the platform's
    events about a command in every namespace. Runtime code publishes any
    kind.

    The event catalog and ``EventBatch`` (``motet_sdk.event_catalog``) are
    re-exported here: ``from motet_sdk.events import EventBatch,
    CommandCompleted``.

    The runtime stamps every event it publishes for command or bundle code
    (``stamp_provenance``): a fresh ``event_id``, the id every delivery of
    the event carries, and ``provenance`` (``publisher``: the bundle or
    ``core``, ``command_id``, ``principal_id``, ``tenant_id``, ``project_id``,
    ``depth``). The project is where the event's handlers run.
    Whatever the publisher put in either is overwritten.

    Pure: no I/O, no environment, no runtime. The runtime's
    ``MotetContext.publish_event``, a hosted bundle's remote context, the
    bundle process upcall servicer, ``MockMotetContext`` and the local
    runtime stand-in all call these functions, so a refusal on a laptop is
    the refusal a worker gives.

Dependencies:
    - typing: the event mapping and the optional refusal message
    - uuid: event ids
    - motet_sdk.event_catalog: the catalog models and EventBatch, re-exported

Usage:
    from motet_sdk.events import event_for_tenant, event_tenant_refusal, namespaced_kind, stamp_provenance

    namespaced_kind("shop", "order_placed")        # "shop.order_placed"
    namespaced_kind("shop", "core.tool_execution_completed")  # raises PermissionError
    stamp_provenance({"kind": "shop.order_placed", "data": {}}, publisher="shop", command_id="c1",
                     principal_id="u1", tenant_id="acme", project_id="default", depth=0)
    # {"kind": ..., "data": {}, "event_id": "<hex>", "provenance": {"publisher": "shop", ...}}

    event_for_tenant({"kind": "order_placed", "data": {"id": 1}}, "acme")
    # {"kind": "order_placed", "data": {"id": 1, "tenant_id": "acme"}}
    event_tenant_refusal({"kind": "x", "data": {"tenant_id": "globex"}}, "acme")
    # "motet.events.publish(): this command publishes as tenant 'acme' ..."
    event_for_tenant({"kind": "x", "data": {"tenant_id": "globex"}}, "acme")
    # raises PermissionError

Notes:
    - Tenants compare without case or surrounding space.
    - A command with no tenant publishes events that name none; an event
      that names one is refused.
    - Runtime code that must publish on a given tenant's channel (vault and
      OAuth changes, MCP lifecycle) calls the event bus directly, not this
      path.
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Mapping, Optional

from motet_sdk.bundle_types import RESERVED_NAMESPACES  # namespaces only the platform publishes in

# Kind endings only the platform publishes: a command's lifecycle, in every namespace.
LIFECYCLE_ENDINGS = ("_started", "_completed", "_failed")


def _norm(tenant_id: Any) -> str:
    return str(tenant_id or "").strip().lower()


def _named_tenants(event: Mapping[str, Any]) -> List[str]:
    """The tenants ``event`` names, at the top level and in ``data``."""
    names = []
    for holder in (event, event.get("data")):
        if isinstance(holder, Mapping):
            named = str(holder.get("tenant_id") or "").strip()
            if named:
                names.append(named)
    return names


def event_tenant_refusal(event: Mapping[str, Any], tenant_id: Optional[str]) -> Optional[str]:
    """Why a command of ``tenant_id`` may not publish ``event``, or None when it may."""
    own = _norm(tenant_id)
    for named in _named_tenants(event):
        if _norm(named) == own:
            continue
        if not own:
            return (f"motet.events.publish(): this command has no tenant, and the event names tenant "
                    f"{named!r}; leave tenant_id out of the event")
        return (f"motet.events.publish(): this command publishes as tenant {str(tenant_id).strip()!r}, "
                f"and the event names tenant {named!r}; leave tenant_id out and the command's tenant is used")
    return None


def event_for_tenant(event: Mapping[str, Any], tenant_id: Optional[str]) -> Dict[str, Any]:
    """``event`` as a command of ``tenant_id`` publishes it; ``PermissionError`` when it names another tenant."""
    reason = event_tenant_refusal(event, tenant_id)
    if reason:
        raise PermissionError(reason)
    out = dict(event)
    own = str(tenant_id or "").strip()
    if not own:
        return out
    if "data" in out and isinstance(out["data"], Mapping):
        out["data"] = {**out["data"], "tenant_id": own}
    else:
        out["tenant_id"] = own
    return out


def namespaced_kind(namespace: Optional[str], kind: Any) -> str:
    """The kind code of a bundle in ``namespace`` publishes ``kind`` as; ``PermissionError`` outside it.

    Runtime code (no namespace, or ``core``) publishes the kind as given.
    """
    name = str(kind or "").strip()
    owner = str(namespace or "").strip()
    if not owner or owner == "core":
        return name
    if not name:
        raise PermissionError("motet.events.publish(): the event has no kind")
    if name.endswith(LIFECYCLE_ENDINGS):
        raise PermissionError(
            f"motet.events.publish(): {name!r} ends in {', '.join(LIFECYCLE_ENDINGS)}, which name a command's "
            f"lifecycle; the platform publishes those. Name the event another way (e.g. order_done)"
        )
    if "." not in name:
        return f"{owner}.{name}"
    if name.startswith(f"{owner}."):
        return name
    head = name.split(".", 1)[0]
    whose = "the platform's" if head in RESERVED_NAMESPACES else f"namespace {head!r}"
    raise PermissionError(
        f"motet.events.publish(): a bundle in namespace {owner!r} publishes only {owner}.* events, and {name!r} "
        f"is in {whose}; publish a kind without a dot (it becomes {owner}.<kind>) or under {owner}."
    )


def new_event_id() -> str:
    """A fresh event id: what every delivery of the event carries."""
    return uuid.uuid4().hex


def stamp_provenance(
    event: Mapping[str, Any], *, publisher: Optional[str], command_id: Any = "", principal_id: Any = "",
    tenant_id: Any = "", project_id: Any = "", depth: Any = 0,
) -> Dict[str, Any]:
    """``event`` with a fresh ``event_id`` and the runtime's ``provenance``; the publisher's values are overwritten."""
    try:
        level = max(0, int(depth or 0))
    except (TypeError, ValueError):
        level = 0
    out = dict(event)
    out["event_id"] = new_event_id()
    out["provenance"] = {
        "publisher": str(publisher or "").strip() or "core",
        "command_id": str(command_id or ""),
        "principal_id": str(principal_id or ""),
        "tenant_id": str(tenant_id or ""),
        "project_id": str(project_id or ""),
        "depth": level,
    }
    return out


from motet_sdk.event_catalog import (  # noqa: E402
    CATALOG_VERSION,
    ApprovalDecided,
    ApprovalRequested,
    ArtifactCreated,
    BundleEvent,
    BundleInstalled,
    CheckFlagged,
    CommandCompleted,
    CommandFailed,
    CommandStarted,
    ConversationCreated,
    EventBatch,
    EventProvenance,
    MotetEvent,
    ScheduleStopped,
    WebhookReceived,
    catalog_model,
    is_triggerable,
    kind_matches,
    model_for_kind,
)

__all__ = [
    "ApprovalDecided",
    "ApprovalRequested",
    "ArtifactCreated",
    "BundleEvent",
    "BundleInstalled",
    "CATALOG_VERSION",
    "CheckFlagged",
    "CommandCompleted",
    "CommandFailed",
    "CommandStarted",
    "ConversationCreated",
    "EventBatch",
    "EventProvenance",
    "LIFECYCLE_ENDINGS",
    "MotetEvent",
    "ScheduleStopped",
    "RESERVED_NAMESPACES",
    "WebhookReceived",
    "catalog_model",
    "is_triggerable",
    "kind_matches",
    "model_for_kind",
    "event_for_tenant",
    "event_tenant_refusal",
    "namespaced_kind",
    "new_event_id",
    "stamp_provenance",
]

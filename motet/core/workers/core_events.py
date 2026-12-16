"""
Motet - Core catalog events: what the platform publishes about a tenant's things

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Publishes the documented ``core.*`` events that are not command
    lifecycle events (``motet_sdk.event_catalog``):
    ``core.conversation_created`` when a conversation is registered for
    the first time, ``core.artifact_created`` when an artifact store puts a
    new artifact, ``core.bundle_installed`` when a tenant's install of a
    bundle version is written, ``core.schedule_stopped`` when a schedule
    ends ``failed`` (``scheduling.stop_notices``). Each goes out on the tenant's event channel
    with ``publisher: core`` provenance; when it is published from inside
    a command, the provenance names that command, its principal, its
    project (the payload's ``project_id`` first; none for
    ``core.bundle_installed``, which is about the whole tenant) and its
    handler depth. Publishing never fails the operation that announced it.

Dependencies:
    - motet.core.workers.events: the event bus
    - motet_sdk.events: stamp_provenance
    - motet.core.commands.context: the running command, when there is one

Usage:
    from motet.core.workers.core_events import publish_core_event

    publish_core_event("core.conversation_created", {"conversation_id": "c1", "principal_id": "u1"},
                       tenant_id="acme")

Notes:
    - The payloads carry ids and metadata, never content: an artifact's
      bytes are read through the artifact store, a conversation's
      messages through the conversation helpers.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

CONVERSATION_CREATED = "core.conversation_created"
ARTIFACT_CREATED = "core.artifact_created"
BUNDLE_INSTALLED = "core.bundle_installed"
APPROVAL_REQUESTED = "core.approval_requested"
APPROVAL_DECIDED = "core.approval_decided"
CHECK_FLAGGED = "core.check_flagged"
SCHEDULE_STOPPED = "core.schedule_stopped"


def _running_command() -> Any:
    try:
        from motet.core.commands.context.core import get_motet_context

        return get_motet_context()
    except Exception:
        return None


def publish_core_event(kind: str, data: Dict[str, Any], *, tenant_id: Optional[str], source: str = "runtime",
                       project_id: Optional[str] = None) -> None:
    """Publish a ``core.*`` catalog event on ``tenant_id``'s channel; logs and returns on any failure.

    ``project_id`` is the project the event came from, where its handlers
    run: the payload's ``project_id``, else the running command's, unless
    given; ``""`` for an event about the whole tenant, which runs in
    ``default``.
    """
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return
    try:
        from motet_sdk.events import stamp_provenance

        from motet.core.workers.events import global_bus

        motet = _running_command()
        command_id = str(getattr(motet, "command_id", "") or "") if motet is not None else ""
        principal_id = str(data.get("principal_id") or (getattr(motet, "principal_id", "") if motet else "") or "")
        if project_id is None:
            project_id = str(data.get("project_id") or (getattr(motet, "project_id", "") if motet else "") or "")
        depth = motet._event_depth() if motet is not None and hasattr(motet, "_event_depth") else 0
        event = stamp_provenance(
            {
                "kind": kind,
                "source": source,
                "data": {**data, "tenant_id": tenant},
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "tags": ["core_event"],
                "metadata": {},
            },
            publisher="core", command_id=command_id, principal_id=principal_id, tenant_id=tenant,
            project_id=project_id, depth=depth,
        )
        global_bus.publish(event)
    except Exception as exc:
        logger.warning("core_event_publish_failed", kind=kind, tenant_id=tenant, error=str(exc),
                       error_type=type(exc).__name__)


def announce_artifact_created(
    artifact_id: str, *, kind: str, content_type: str, size_bytes: Optional[int], source_artifact_id: Optional[str],
    metadata: Optional[Dict[str, Any]], tenant_id: Optional[str], principal_id: Optional[str],
    project_id: Optional[str],
) -> None:
    """``core.artifact_created`` for an artifact a store just put."""
    bundle_id = (metadata or {}).get("bundle_id") if isinstance(metadata, dict) else None
    publish_core_event(ARTIFACT_CREATED, {
        "artifact_id": artifact_id,
        "kind": kind or "unknown",
        "content_type": content_type or "",
        "size_bytes": size_bytes,
        "source_artifact_id": source_artifact_id,
        "principal_id": principal_id or "",
        "project_id": project_id or "",
        "bundle_id": str(bundle_id) if bundle_id else None,
    }, tenant_id=tenant_id, source="artifact_store")


__all__ = [
    "APPROVAL_DECIDED",
    "APPROVAL_REQUESTED",
    "ARTIFACT_CREATED",
    "BUNDLE_INSTALLED",
    "CHECK_FLAGGED",
    "CONVERSATION_CREATED",
    "announce_artifact_created",
    "publish_core_event",
]

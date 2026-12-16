"""
Motet - Records: "this organization's records changed"

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    The one way a writer of a record that a page watches says it changed:
    ``records_changed(tenant_id, records, task_ids)`` publishes one small
    message on the organization's ``{tenant}:records:changed`` channel,
    naming the records (``runs``, ``approvals``, ``cost``, ...) and, for
    runs, the task ids. The API's event hub delivers it to the
    organization's open pages as a ``records.changed`` event, and each page
    refetches its own record through the usual permission checks. A
    message says only that a record changed, never what.

    Writers: the audit ingest after it writes an organization's rows, and
    every direct writer of a watched record (approvals, schedules, tool
    policy and check settings, the action record's settings, budgets),
    after the write commits. Seats never call it: they write streams, and
    the ingest speaks for them.

Dependencies:
    - motet.core.distributed.redis_manager: the publishing client
    - motet.core.distributed.tenant_keys: the channel name
    - motet.core.distributed.tenant_valkey_sleep: ``is_asleep_error`` (a sleeping tenant's answer)

Usage:
    from motet.core.records.changed import records_changed

    records_changed("acme", {"approvals"})
    records_changed("acme", {"runs"}, task_ids=["task-1"], redis=client)

Notes:
    - It never raises: a lost message makes a page late (it refetches on
      reconnect and on its fallback), never wrong.
    - A tenant whose Valkey sleeps answers the publish ``ASLEEP``: no page
      listens on its channel then, so that is logged at info; any other
      failure is a warning.
    - The channel is not the organization's event channel
      (``{tenant}:events:channel``): every worker subscribes to those for
      its event observers, and only the API's hubs listen to this one.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key

logger = structlog.get_logger(__name__)

CHANNEL_LOGICAL = "records:changed"
#: The event kind the API's hub delivers the message as.
EVENT_KIND = "records.changed"
#: Task ids a message names at most (a busy pass names the rest only as ``runs``).
MAX_TASK_IDS = 50
CLIENT_ID = "records_changed"


def records_changed_channel(tenant_id: str) -> str:
    """``{tenant}:records:changed``."""
    return tenant_key(tenant_id, CHANNEL_LOGICAL)


def records_changed(tenant_id: Optional[str], records: Iterable[str], *, task_ids: Iterable[str] = (),
                    redis: Optional[Any] = None) -> None:
    """Publish that ``records`` changed for ``tenant_id``; nothing when there is no tenant or record. Never raises."""
    tenant = normalize_tenant_id(tenant_id)
    names = sorted({str(r) for r in records if r})
    if not tenant or not names:
        return
    ids = list(dict.fromkeys(str(t) for t in task_ids if t))[:MAX_TASK_IDS]
    payload = json.dumps({"records": names, "task_ids": ids, "at": datetime.now(timezone.utc).isoformat()},
                         separators=(",", ":"))
    try:
        if redis is None:
            from motet.core.distributed.redis_manager import get_portal_redis_client

            redis = get_portal_redis_client(CLIENT_ID)
        redis.publish(records_changed_channel(tenant), payload)
    except Exception as exc:
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        if is_asleep_error(exc):  # a sleeping tenant's listeners are parked: their pages catch up at the fallback refetch
            logger.info("records_changed_publish_asleep", tenant_id=tenant, records=names)
            return
        logger.warning("records_changed_publish_failed", tenant_id=tenant, records=names, error=str(exc),
                       error_type=type(exc).__name__)


__all__ = ["CHANNEL_LOGICAL", "EVENT_KIND", "MAX_TASK_IDS", "records_changed", "records_changed_channel"]

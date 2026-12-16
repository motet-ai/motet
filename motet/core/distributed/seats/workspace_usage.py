"""
Motet - Workspace usage: each kept workspace's last reported disk use and last call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Every answer of a workspace's link carries ``scratch``: the bytes
    ``/scratch`` uses and holds. The worker that made the request writes
    them here for a kept workspace, with the managed processes the answer
    names running and the time of the request: one hash per tenant
    (``{T}:workspace:usage``), the seat id to a JSON value
    ``{"used_bytes", "total_bytes", "running", "at"}``. A released workspace
    keeps its last value. The seat registry's record is the platform's; this hash is
    the part of a workspace's record its owning worker writes.

    Readers join it to the registry's workspace records: the API's
    workspace lists (used, limit, last call, running processes), the
    tenant's workspace storage at ensure (``kept_used_bytes``) and
    held-volume metering. The platform drops a workspace's
    entry when it discards the workspace, and the idle pass drops entries
    whose seat no longer has a record.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client (a
      tenant worker writes under its own tenant prefix, the platform and
      the API read)
    - motet.core.distributed.tenant_keys: ``tenant_key``

Usage:
    from motet.core.distributed.seats.workspace_usage import note_usage, read_usage, WorkspaceUsage

    note_usage("acme", "workspace_72e83b45c66f", {"used_bytes": 1 << 30, "total_bytes": 5 << 30}, running=["web"])
    usage = read_usage("acme")["workspace_72e83b45c66f"]   # WorkspaceUsage
    usage.used_fraction                                    # 0.2

Notes:
    - ``note_usage`` is best effort: a call's answer never depends on it,
      so a write that fails is logged and the call goes on.
    - Fresh workspaces are not recorded: each is discarded after its call.
    - A value that cannot be parsed is left out of a read, as if no call
      had reported.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

import structlog

logger = structlog.get_logger(__name__)

USAGE_LOGICAL = "workspace:usage"


@dataclass(frozen=True)
class WorkspaceUsage:
    """A kept workspace's last report: ``/scratch`` used and total bytes, its running managed processes, and when (the last call)."""

    used_bytes: int
    total_bytes: int
    at: float
    running: Tuple[str, ...] = ()

    @property
    def used_fraction(self) -> float:
        return self.used_bytes / self.total_bytes if self.total_bytes > 0 else 0.0


def _client() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("workspace_usage")


def usage_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, USAGE_LOGICAL)


def parse_scratch(scratch: Any) -> Optional[Dict[str, int]]:
    """A link answer's ``scratch`` as ``{"used_bytes", "total_bytes"}``; None when it carries none."""
    if not isinstance(scratch, Mapping):
        return None
    try:
        used, total = int(scratch["used_bytes"]), int(scratch["total_bytes"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"used_bytes": max(0, used), "total_bytes": max(0, total)}


def note_usage(
    tenant_id: str, seat_id: str, scratch: Mapping[str, int], *, running: Sequence[str] = (), now: Optional[float] = None,
) -> None:
    """Record a kept workspace's report, its running managed processes and the time of its call; a write that fails is logged."""
    value = json.dumps({**scratch, "running": [str(name) for name in running],
                        "at": time.time() if now is None else float(now)})
    try:
        _client().hset(usage_key(tenant_id), seat_id, value)
    except Exception as exc:  # the call's answer stands without its usage
        logger.warning("workspace_usage_not_recorded", tenant_id=tenant_id, seat_id=seat_id,
                       error_type=type(exc).__name__, error=str(exc))


def read_usage(tenant_id: str) -> Dict[str, WorkspaceUsage]:
    """The tenant's reports by seat id. Raises when the hash cannot be read."""
    from motet.core.utils.redis_decode import redis_text

    found: Dict[str, WorkspaceUsage] = {}
    for field, raw in (_client().hgetall(usage_key(tenant_id)) or {}).items():
        try:
            row = json.loads(redis_text(raw))
            found[redis_text(field)] = WorkspaceUsage(int(row["used_bytes"]), int(row["total_bytes"]), float(row["at"]),
                                                      tuple(str(name) for name in row.get("running") or ()))
        except (KeyError, TypeError, ValueError):
            continue
    return found


def kept_used_bytes(tenant_id: str, records: Iterable[Any]) -> int:
    """The bytes the tenant's kept workspaces use, by their last reports (a workspace with none counts nothing).

    ``records`` are seat registry records; a fresh workspace's is left out.
    Raises when the reports cannot be read.
    """
    from motet.core.distributed.seats.roles import is_fresh_workspace

    reports = read_usage(tenant_id)
    return sum(reports[r.seat_id].used_bytes for r in records
               if r.seat_id in reports and not is_fresh_workspace(r))


def forget_usage(tenant_id: str, seat_ids: Iterable[str]) -> None:
    """Drop these workspaces' reports (discarded, or no record left). Raises when it cannot be written."""
    ids = [s for s in seat_ids if s]
    if ids:
        _client().hdel(usage_key(tenant_id), *ids)


__all__ = [
    "USAGE_LOGICAL", "WorkspaceUsage", "forget_usage", "kept_used_bytes", "note_usage", "parse_scratch", "read_usage",
    "usage_key",
]

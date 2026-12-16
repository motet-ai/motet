"""
Motet - Warm a tenant's seats from the platform container

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Sends ``core.ensure_tenant_seat`` for each tenant named on the command
    line to the platform role and waits for its answer, so a tenant's Core
    seat is up
    before the first request. ``motet local up`` runs it inside the
    platform container once the platform role serves, to warm the seeded
    tenant; the command is the same one wake on demand sends.

Dependencies:
    - motet.core.commands.builtin.tenancy: ensure_tenant_seat
    - motet.core.workers.command_invoker: dispatch to the platform role and wait
    - motet.core.workers.worker_utils: PLATFORM_TARGET

Usage:
    docker compose exec -T platform python -m motet.core.distributed.seats.warm acme
    # prints one line per tenant: SEAT_WARM_OK tenant_id=acme worker_id=core_… elapsed_s=…

Notes:
    - Runs with the platform container's own Valkey access: the command goes
      out under the platform tenant, as an operator's ensure does.
    - Exits 1 when any tenant's ensure fails; the others are still tried.
"""

from __future__ import annotations

import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

import structlog

logger = structlog.get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = 600


def _envelope_data(result: Any) -> Dict[str, Any]:
    """The command's data from the invoker's answer (the envelope, or the communicator's ``completed`` wrapper)."""
    if not isinstance(result, dict):
        return {}
    inner = result.get("result") if result.get("status") == "completed" else result
    data = inner.get("data") if isinstance(inner, dict) else None
    return data if isinstance(data, dict) else {}


def warm_tenant(tenant_id: str, *, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Ensure ``tenant_id``'s seats; the ensure's answer, raising when it names no worker seat."""
    from motet.core.commands.builtin.tenancy import ensure_tenant_seat
    from motet.core.commands.command_data_classes import EnsureTenantSeatData
    from motet.core.workers.command_invoker import new_global_invoker
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    new_global_invoker.initialize()
    task_id = str(uuid.uuid4())
    cmd = ensure_tenant_seat(
        task_id=task_id,
        conversation_id=f"seat-warm-{task_id}",
        tenant_id="platform",
        data=EnsureTenantSeatData(tenant_id=tenant_id, requested_by="motet local up"),
        target_worker_id=PLATFORM_TARGET,
        timeout_seconds=timeout_seconds,
    )
    result = new_global_invoker.execute_command(cmd, target_worker_id=PLATFORM_TARGET)
    data = _envelope_data(result)
    if not data.get("worker_id"):
        raise RuntimeError(f"ensure_tenant_seat for {tenant_id!r} returned no seat: {str(result)[:500]}")
    return data


def main(argv: Optional[Sequence[str]] = None) -> int:
    tenants: List[str] = [t.strip() for t in (sys.argv[1:] if argv is None else argv) if t.strip()]
    if not tenants:
        print("usage: python -m motet.core.distributed.seats.warm TENANT [TENANT ...]", file=sys.stderr)
        return 2
    failed = 0
    for tenant_id in tenants:
        started = time.monotonic()
        try:
            data = warm_tenant(tenant_id)
        except Exception as exc:
            failed += 1
            logger.error("seat_warm_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__,
                         exc_info=True)
            print(f"SEAT_WARM_FAILED tenant_id={tenant_id} error={exc}")
            continue
        print(
            f"SEAT_WARM_OK tenant_id={tenant_id} worker_id={data.get('worker_id')} "
            f"elapsed_s={time.monotonic() - started:.1f}"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

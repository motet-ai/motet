"""
Motet - Media Seat Wake

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    What a tenant's media seat does with each wake payload. The golden is
    one per host on the ``media`` image (the worker image plus ffmpeg) and
    names no tenant; the wake payload carries ``worker_kind`` (``media``)
    and ``assigned_tenant_id``. Before the seat reconnects and registers it
    takes both (``worker_assignment.adopt_seat_kind``): the worker serves
    only the ``core.media`` component (``motet.core.workers.components``)
    for that tenant.

    Idempotent: a warm restore applies the same values again.

Dependencies:
    - motet.core.workers.components: ``KIND_MEDIA``
    - motet.core.workers.worker_assignment: adopt_seat_kind

Usage:
    from motet.core.seat.media import apply_media_wake
    apply_media_wake(resume_payload)   # from entry._apply_seat

Notes:
    - A payload whose ``worker_kind`` is not ``media`` is refused.
"""

from __future__ import annotations

import sys
from typing import Any, Dict


def _log(message: str) -> None:
    print(f"[seat-media] {message}", file=sys.stderr, flush=True)


def apply_media_wake(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a media seat's wake payload; raises for a kind other than ``media`` or a missing tenant."""
    from motet.core.workers.components import KIND_MEDIA
    from motet.core.workers.worker_assignment import adopt_seat_kind

    tenant_id = adopt_seat_kind(KIND_MEDIA, payload)
    _log(f"MEDIA_SEAT_WAKE tenant={tenant_id}")
    return {"tenant_id": tenant_id, "worker_kind": KIND_MEDIA}

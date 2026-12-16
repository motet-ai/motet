"""
Motet - UTC Timestamps

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    One spelling of "now" for records that store a wall-clock timestamp as
    text: the current UTC time in ISO 8601 with whole seconds and an explicit
    offset, e.g. ``2026-10-05T18:41:24+00:00``. Registries (tenants, tenant
    domains, surfaces) stamp ``created_at`` / ``updated_at`` with it.

Dependencies:
    - datetime: the aware UTC clock

Usage:
    from motet.core.utils.timestamps import utcnow_iso

    record["updated_at"] = utcnow_iso()

Notes:
    - Imports nothing from motet, so any module can use it.
    - Seconds precision keeps stored values short and stable for display;
      use ``datetime.now(timezone.utc)`` directly where sub-second order matters.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow_iso() -> str:
    """The current UTC time as ISO 8601 with whole seconds and ``+00:00``."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


__all__ = ["utcnow_iso"]

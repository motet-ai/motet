"""
Motet - Admin access to members' data: the organization's setting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Whether an organization's admins, and platform staff acting in it, may
    read its members' private content: ``catalog.tenants.admin_data_access``.
    ``with_reason`` (the default) lets an admin read inside a case or with a
    reason, each read recorded; ``off`` lets nobody but the person read
    their private files, memories or conversations. It decides nothing about
    what a member shares with the project (``file_sharing``) or what the
    agent searches (always the person's own and the project's shared).

Dependencies:
    - enum: the two values

Usage:
    from motet.core.tenancy.admin_data_access import AdminDataAccess, parse_admin_data_access

    setting = parse_admin_data_access(row.get("admin_data_access"))
    if setting is AdminDataAccess.OFF:
        ...

Notes:
    - A tenant row written before the setting existed reads ``with_reason``
      (the column's default).
    - Admin reads happen in the API, which reads the catalog; no seat reads
      the setting, so it is not projected.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class AdminDataAccess(str, Enum):
    """Whether admins may read members' private content (inside a case or with a reason)."""

    WITH_REASON = "with_reason"
    OFF = "off"


DEFAULT_ADMIN_DATA_ACCESS = AdminDataAccess.WITH_REASON


def parse_admin_data_access(value: Any) -> AdminDataAccess:
    """A stored or requested setting; blank is the default, anything unknown is refused (ValueError)."""
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_ADMIN_DATA_ACCESS
    return AdminDataAccess(text)


__all__ = ["AdminDataAccess", "DEFAULT_ADMIN_DATA_ACCESS", "parse_admin_data_access"]

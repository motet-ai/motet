"""
Motet - A project's setting: may members give agents' own code their accounts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The agent's own code in a workspace can act as a person at a service
    (``gh``, ``git``) when that person grants it one of their Lockbox
    entries. Whether members of a project may do that at all is the
    project's setting, **off by default**: with it off no member can grant
    an entry to a chat, to one of their own workspaces or to all their
    chats, and a grant made while it was on is not used. With it on, any
    member may grant their own entries, and only their own.

    The setting is a column of the project's row in the catalog
    (``catalog.projects.agent_accounts``, ``on`` or ``off``). The tenant
    projection writes every project's setting to one hash,
    ``{tenant}:tenant:catalog_agent_accounts`` (project id to setting), so
    a worker seat reads it from the tenant's own Valkey with no catalog
    login: ``projected_agent_accounts``.

Dependencies:
    - motet.core.distributed.tenant_keys: the tenant's key
    - motet.core.distributed.redis_manager: the portal-aware client, imported where it is read

Usage:
    from motet.core.tenancy.agent_accounts import parse_agent_accounts, projected_agent_accounts

    parse_agent_accounts("on")                                 # True; "" and "off" are False
    projected_agent_accounts(None, "acme", "research")         # True, False, or None when nothing is projected

Notes:
    - ``projected_agent_accounts`` answers None when the projection holds
      nothing for the project. A caller treats None as off: the setting is
      a permission, and a permission that cannot be read is not given.
    - Turning the setting off deletes no use record. The records are kept,
      so turning it on again restores what each person had granted.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.redis_decode import redis_text

#: The projected hash, under ``{tenant}:tenant:`` (readable by the tenant's seats).
AGENT_ACCOUNTS_LOGICAL = "tenant:catalog_agent_accounts"
AGENT_ACCOUNTS_ON = "on"
AGENT_ACCOUNTS_OFF = "off"
AGENT_ACCOUNTS_VALUES = (AGENT_ACCOUNTS_OFF, AGENT_ACCOUNTS_ON)


def parse_agent_accounts(value: Any) -> bool:
    """A stored or requested setting as a bool; empty is off, and anything unknown is refused (ValueError)."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("", AGENT_ACCOUNTS_OFF):
        return False
    if text == AGENT_ACCOUNTS_ON:
        return True
    raise ValueError(f"agent_accounts is one of {', '.join(AGENT_ACCOUNTS_VALUES)}")


def agent_accounts_value(enabled: bool) -> str:
    """The setting as the catalog and the projection store it."""
    return AGENT_ACCOUNTS_ON if enabled else AGENT_ACCOUNTS_OFF


def agent_accounts_key(tenant_id: str) -> str:
    """The tenant's projected hash of each project's setting."""
    return tenant_key(tenant_id, AGENT_ACCOUNTS_LOGICAL)


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("agent_accounts", sync_client=get_sync_redis_client("agent_accounts"))


def projected_agent_accounts(redis: Any, tenant_id: str, project_id: str) -> Optional[bool]:
    """The project's setting from the projection (``redis`` None: the portal-aware client); None when nothing is
    projected for the project, which a caller reads as off."""
    mapping: Dict[Any, Any] = (redis or _redis()).hgetall(agent_accounts_key(tenant_id)) or {}
    settings = {redis_text(k): redis_text(v) for k, v in mapping.items()}
    if project_id not in settings:
        return None
    try:
        return parse_agent_accounts(settings[project_id])
    except ValueError:
        return None


__all__ = [
    "AGENT_ACCOUNTS_LOGICAL", "AGENT_ACCOUNTS_OFF", "AGENT_ACCOUNTS_ON", "AGENT_ACCOUNTS_VALUES", "agent_accounts_key",
    "agent_accounts_value", "parse_agent_accounts", "projected_agent_accounts",
]

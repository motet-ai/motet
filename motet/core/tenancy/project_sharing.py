"""
Motet - Project sharing settings

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Who may share something with a project. A project has one setting per
    kind of thing shared (``SharedKind``): ``file_sharing`` for files and
    ``workflow_sharing`` for authored workflows, each a column of
    ``catalog.projects``. Both take the same values (``ProjectSharing``):
    ``members`` lets any member share what they own; ``admins`` only an
    owner who is a tenant admin; ``off`` nobody. A setting decides who may
    share, never what is shared: changing it unshares nothing.

    The tenant projection writes every project's settings to one hash per
    kind, ``{tenant}:tenant:catalog_<kind>`` (project id to setting), which
    a seat may read and never write, so core and bundle code without the
    catalog login can check it (``projected_sharing``).

Dependencies:
    - motet.core.distributed.tenant_keys: the tenant-scoped key
    - motet.core.utils.redis_decode: hash values as text
    - motet.core.distributed.redis_manager: the portal-aware client a seat reads the projection with

Usage:
    from motet.core.tenancy.project_sharing import ProjectSharing, SharedKind, projected_sharing

    setting = projected_sharing(None, "acme", "default", SharedKind.WORKFLOWS)   # None: not projected yet
    if setting is ProjectSharing.MEMBERS:
        ...

Notes:
    - A project row written before a setting's column existed reads
      ``members`` (the column's default).
    - ``projected_sharing`` returns None when the hash is missing (Valkey
      lost it, until the platform's reconcile); callers refuse a share then
      rather than guess.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, Optional

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.redis_decode import redis_text


class ProjectSharing(str, Enum):
    """Who may share a thing of one kind with the project."""

    MEMBERS = "members"
    ADMINS = "admins"
    OFF = "off"


DEFAULT_SHARING = ProjectSharing.MEMBERS


class SharedKind(str, Enum):
    """What is shared; the value is the setting's column on ``catalog.projects`` and its projection's name."""

    FILES = "file_sharing"
    WORKFLOWS = "workflow_sharing"

    @property
    def logical(self) -> str:
        """The projected hash, under ``{tenant}:`` (readable by the tenant's seats)."""
        return f"tenant:catalog_{self.value}"


def parse_sharing(value: Any) -> ProjectSharing:
    """A stored or requested setting; empty reads the default, anything unknown is refused (ValueError)."""
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_SHARING
    return ProjectSharing(text)


def sharing_key(tenant_id: str, kind: SharedKind) -> str:
    """The tenant's projected settings hash for ``kind``."""
    return tenant_key(tenant_id, kind.logical)


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("project_sharing", sync_client=get_sync_redis_client("project_sharing"))


def projected_sharing(redis: Any, tenant_id: str, project_id: str, kind: SharedKind) -> Optional[ProjectSharing]:
    """The project's ``kind`` setting from the projection (``redis`` None: the portal-aware client); None when
    nothing is projected for the project."""
    mapping: Dict[Any, Any] = (redis or _redis()).hgetall(sharing_key(tenant_id, kind)) or {}
    if not mapping:
        return None
    settings = {redis_text(k): redis_text(v) for k, v in mapping.items()}
    if project_id not in settings:
        return None
    return parse_sharing(settings[project_id])


def may_share(setting: Optional[ProjectSharing], *, is_owner: bool, is_admin: bool) -> bool:
    """Whether a person may share a thing under the project's setting (None: the setting is unknown). Only its
    owner ever shares it."""
    if not is_owner or setting is None:
        return False
    if setting is ProjectSharing.MEMBERS:
        return True
    return setting is ProjectSharing.ADMINS and is_admin


def may_unshare(*, is_owner: bool, is_admin: bool) -> bool:
    """The owner or a tenant admin may stop sharing a thing, whatever the setting."""
    return is_owner or is_admin


__all__ = [
    "DEFAULT_SHARING",
    "ProjectSharing",
    "SharedKind",
    "may_share",
    "may_unshare",
    "parse_sharing",
    "projected_sharing",
    "sharing_key",
]

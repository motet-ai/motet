"""
Motet - The action record: where an organization keeps what its agents did

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    The action record is the activity record's ``actions`` level: one
    entry per tool call and one per turn, kept for review. It is off until
    a tenant admin turns it on for the organization, a project, an agent,
    or an agent in one project (``catalog.action_record_scopes``), each
    with a retention of 7 to 365 days (90 by default). Each change is an
    Audit row, written first.

    Each change moves the tenant's ``oversight`` revision and projects the
    scopes, with the organization's admin data access setting, the
    machine checks' settings (``motet.core.oversight.checks``) and whether
    agents may use the provider's own tools
    (``motet.core.oversight.provider_tools``), to
    ``{tenant}:policy:oversight`` (read-only for seats). The recorder in
    every seat and worker reads it (``actions_scope``, cached
    ``CACHE_SECONDS``): a command covered by a scope writes its entry, its
    content sealed; under ``off`` the entry keeps its clear part only.
    Changing the setting re-projects (``setting_changed``), so a switch to
    ``off`` stops content from being recorded within the cache's window.

Dependencies:
    - motet.core.records.catalog: the catalog pool and revisions
    - motet.core.records.cache: revision-first projection and its reconcile
    - motet.core.audit.events: the Audit rows

Usage:
    from motet.core.oversight.action_record import actions_scope, add_scope

    add_scope("acme", project_id="default", retention_days=90, actor="admin-1")
    actions_scope("acme", "default", "core.default")   # ActionScope(retention_days=90, keep_content=True)

Notes:
    - When several scopes cover a command, the longest retention wins.
    - A seat reads the projection only; with none, nothing is recorded.
    - ``imf.catalog.project`` rebuilds a projection Valkey lost.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, product_key, tenant_key
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

FAMILY = "oversight"
SENTINEL_KEY = product_key("catalog:projected:oversight")
CACHE_SECONDS = 15.0
DEFAULT_RETENTION_DAYS = 90
MIN_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 365

AUDIT_SCOPE_ADDED = "action_record.scope_added"
AUDIT_SCOPE_REMOVED = "action_record.scope_removed"


class ActionRecordError(ValueError):
    """A scope that cannot be stored (retention out of range, or one for that project and agent exists)."""


@dataclass(frozen=True)
class RecordScope:
    """Where the action record is on, and for how long its entries are kept."""

    scope_id: str
    tenant_id: str
    retention_days: int
    project_id: str = ""
    agent_id: str = ""
    created_by: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def covers(self, project_id: Optional[str], agent_id: Optional[str]) -> bool:
        if self.project_id and self.project_id != (project_id or ""):
            return False
        return not self.agent_id or self.agent_id == (agent_id or "")

    def to_json(self) -> Dict[str, Any]:
        out = asdict(self)
        out["created_at"] = self.created_at.isoformat()
        return out

    @classmethod
    def from_json(cls, raw: Dict[str, Any]) -> "RecordScope":
        created = raw.get("created_at")
        return cls(scope_id=str(raw["scope_id"]), tenant_id=str(raw.get("tenant_id") or ""),
                   retention_days=int(raw["retention_days"]), project_id=str(raw.get("project_id") or ""),
                   agent_id=str(raw.get("agent_id") or ""), created_by=str(raw.get("created_by") or ""),
                   created_at=datetime.fromisoformat(created) if created else datetime.now(timezone.utc))


@dataclass(frozen=True)
class ActionScope:
    """What the recorder needs for one command: how long to keep its entry, and whether to seal its content."""

    retention_days: int
    keep_content: bool


def scope_for(scopes: Sequence[RecordScope], project_id: Optional[str], agent_id: Optional[str]) -> Optional[int]:
    """The retention of the longest-kept scope covering the command; None when none does."""
    days = [s.retention_days for s in scopes if s.covers(project_id, agent_id)]
    return max(days) if days else None


def validate_retention(days: Optional[int]) -> int:
    value = DEFAULT_RETENTION_DAYS if days is None else int(days)
    if not MIN_RETENTION_DAYS <= value <= MAX_RETENTION_DAYS:
        raise ActionRecordError(f"Keep entries {MIN_RETENTION_DAYS} to {MAX_RETENTION_DAYS} days")
    return value


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

_COLUMNS = ("scope_id", "tenant_id", "project_id", "agent_id", "retention_days", "created_by", "created_at")


def _scope(values: Sequence[Any]) -> RecordScope:
    row = dict(zip(_COLUMNS, values))
    return RecordScope(scope_id=row["scope_id"], tenant_id=row["tenant_id"], retention_days=int(row["retention_days"]),
                       project_id=row["project_id"] or "", agent_id=row["agent_id"] or "",
                       created_by=row["created_by"] or "", created_at=row["created_at"])


class ActionScopeRecord:
    """What the action record API and the projection need from ``catalog.action_record_scopes``."""

    def list(self, tenant_id: str) -> List[RecordScope]: raise NotImplementedError
    def add(self, scope: RecordScope) -> bool:
        """Store the scope and move the revision; False when one for that project and agent exists."""
        raise NotImplementedError
    def remove(self, tenant_id: str, scope_id: str) -> Optional[RecordScope]:
        """Delete the scope and move the revision; the scope, or None when there is no such scope."""
        raise NotImplementedError
    def touch(self, tenant_id: str) -> int:
        """Move the revision (the projection carries a setting that changed); the new revision."""
        raise NotImplementedError
    def revision(self, tenant_id: str) -> int: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError


class PostgresActionScopeRecord(ActionScopeRecord):
    """``catalog.action_record_scopes`` through the catalog login."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def list(self, tenant_id: str) -> List[RecordScope]:
        def _fn(cur: Any) -> List[RecordScope]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.action_record_scopes WHERE tenant_id = %s "
                        "ORDER BY project_id, agent_id", (tenant_id,))
            return [_scope(values) for values in cur.fetchall()]

        result: List[RecordScope] = self.pool.run("action_scopes_list", _fn)
        return result

    def add(self, scope: RecordScope) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute(
                    f"INSERT INTO catalog.action_record_scopes ({', '.join(_COLUMNS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_COLUMNS))}) ON CONFLICT (tenant_id, project_id, agent_id) DO NOTHING",
                    (scope.scope_id, scope.tenant_id, scope.project_id, scope.agent_id, scope.retention_days,
                     scope.created_by, scope.created_at))
                if cur.rowcount != 1:
                    return False
                bump_revision(cur, FAMILY, scope.tenant_id)
                return True

        return bool(self.pool.run("action_scopes_add", _fn))

    def remove(self, tenant_id: str, scope_id: str) -> Optional[RecordScope]:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> Optional[RecordScope]:
            with cur.connection.transaction():
                cur.execute(f"DELETE FROM catalog.action_record_scopes WHERE tenant_id = %s AND scope_id = %s "
                            f"RETURNING {', '.join(_COLUMNS)}", (tenant_id, scope_id))
                found = cur.fetchone()
                if not found:
                    return None
                bump_revision(cur, FAMILY, tenant_id)
                return _scope(found)

        result: Optional[RecordScope] = self.pool.run("action_scopes_remove", _fn)
        return result

    def touch(self, tenant_id: str) -> int:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> int:
            with cur.connection.transaction():
                return bump_revision(cur, FAMILY, tenant_id)

        result: int = self.pool.run("action_scopes_touch", _fn)
        return result

    def revision(self, tenant_id: str) -> int:
        def _fn(cur: Any) -> int:
            cur.execute("SELECT rev FROM catalog.revisions WHERE family = %s AND owner = %s", (FAMILY, tenant_id))
            found = cur.fetchone()
            return int(found[0]) if found else 0

        result: int = self.pool.run("action_scopes_revision", _fn)
        return result

    def revisions(self) -> List[Tuple[str, int]]:
        from motet.core.records.catalog import family_revisions

        return family_revisions(self.pool, FAMILY)


record_slot: RecordSlot[ActionScopeRecord] = RecordSlot(PostgresActionScopeRecord)
get_action_scope_record = record_slot.get


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def policy_key(tenant_id: str) -> str:
    """``{tenant}:policy:oversight``: read-only for seats."""
    return tenant_key(tenant_id, "policy:oversight")


def revision_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "policy:oversight:rev")


def _admin_data_access(tenant_id: str) -> str:
    from motet.core.tenancy.tenant_registry import TenantRegistry

    return TenantRegistry().get_tenant(tenant_id).admin_data_access.value


def project_action_record(redis: Any, record: ActionScopeRecord, tenant_id: str) -> bool:
    """Project a tenant's scopes and setting at its revision; True when Valkey took it. Never raises."""
    from motet.core.records.cache import ProjectionOp, project

    try:
        revision = record.revision(tenant_id)
        if revision <= 0:
            return False
        from motet.core.oversight.checks import get_check_setting_record
        from motet.core.oversight.provider_tools import get_provider_tool_setting_record

        scopes = [s.to_json() for s in record.list(tenant_id)]
        checks = [c.to_json() for c in get_check_setting_record().list(tenant_id)]
        provider_tools = [p.to_json() for p in get_provider_tool_setting_record().list(tenant_id)]
        return project(redis, revision_key(tenant_id), revision, [ProjectionOp.hash(policy_key(tenant_id), {
            "scopes": json.dumps(scopes, separators=(",", ":")), "admin_data_access": _admin_data_access(tenant_id),
            "checks": json.dumps(checks, separators=(",", ":")),
            "provider_tools": json.dumps(provider_tools, separators=(",", ":")),
        })])
    except Exception as exc:
        logger.error("action_record_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_action_record_projection(redis: Any, record: ActionScopeRecord, *,
                                       force: bool = False) -> Dict[str, Any]:
    """Project every tenant's scopes that Valkey lost or holds behind the record."""
    from motet.core.records.cache import reconcile_projection

    return reconcile_projection(
        redis, label=FAMILY, sentinel_key=SENTINEL_KEY, revisions=record.revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_action_record(redis, record, tenant_id), force=force,
    )


@dataclass(frozen=True)
class OversightPolicy:
    """The tenant's projected oversight policy: where the record is kept, whether with content, the checks' settings."""

    scopes: Tuple[RecordScope, ...] = ()
    keep_content: bool = True
    checks: Tuple[Any, ...] = ()
    provider_tools: Tuple[Any, ...] = ()


_cache: Dict[str, Tuple[float, Optional[OversightPolicy]]] = {}


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("oversight")


def projected_policy(tenant_id: Optional[str]) -> Optional[OversightPolicy]:
    """The tenant's oversight policy from its projection, cached; empty when none; None when unreadable (logged)."""
    from motet.core.oversight.checks import CheckSetting
    from motet.core.oversight.provider_tools import ProviderToolSetting
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return None
    now = time.monotonic()
    cached = _cache.get(tenant)
    if cached and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    found: Optional[OversightPolicy] = None
    try:
        raw_scopes, raw_setting, raw_checks, raw_provider = _redis().hmget(
            policy_key(tenant), ["scopes", "admin_data_access", "checks", "provider_tools"])
        found = OversightPolicy(
            scopes=tuple(RecordScope.from_json(s) for s in json.loads(redis_text(raw_scopes))) if raw_scopes else (),
            keep_content=redis_text(raw_setting) != "off",
            checks=tuple(CheckSetting.from_json(c) for c in json.loads(redis_text(raw_checks))) if raw_checks else (),
            provider_tools=tuple(ProviderToolSetting.from_json(p) for p in json.loads(redis_text(raw_provider)))
            if raw_provider else ())
    except Exception as exc:  # recording and checks are best effort; the command runs either way
        logger.warning("oversight_policy_unreadable", tenant_id=tenant, error=str(exc),
                       error_type=type(exc).__name__)
    _cache[tenant] = (now, found)
    return found


def actions_scope(tenant_id: Optional[str], project_id: Optional[str],
                  agent_id: Optional[str]) -> Optional[ActionScope]:
    """Whether the action record covers a command here, for how long, and whether its content is sealed in."""
    policy = projected_policy(tenant_id)
    if policy is None:
        return None
    days = scope_for(policy.scopes, project_id, agent_id)
    return None if days is None else ActionScope(retention_days=days, keep_content=policy.keep_content)


def forget_cache() -> None:
    """Drop the cached scopes (tests, and the API after a change it made)."""
    _cache.clear()


def scopes_for_project(tenant_id: str, project_id: str) -> List[RecordScope]:
    """The scopes that cover anything in a project (reads the record)."""
    return [s for s in get_action_scope_record().list(tenant_id) if not s.project_id or s.project_id == project_id]


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------


def _where(scope: RecordScope) -> str:
    where = f"project {scope.project_id}" if scope.project_id else "every project"
    return where + (f", agent {scope.agent_id}" if scope.agent_id else "")


def _audit(command_type: str, scope: RecordScope, actor: str) -> None:
    """One Audit row for a scope change, written strictly first (raises when it cannot be)."""
    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"action_record:{scope.tenant_id}",
        "tenant_id": scope.tenant_id, "principal_id": actor, "project_id": scope.project_id or None,
        "detail": f"action record in {_where(scope)}, kept {scope.retention_days} days",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def project_after_change(tenant_id: str, record: ActionScopeRecord, redis: Any = None) -> None:
    """Project the tenant's oversight policy after a change (the reconcile repairs a failure); drop the cache."""
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        target = redis or get_sync_redis_client("oversight")
        if not project_action_record(target, record, tenant_id):
            target.delete(policy_key(tenant_id))
    except Exception as exc:
        # The platform's reconcile projects it within its pass.
        logger.error("action_record_project_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
    forget_cache()


def add_scope(tenant_id: str, *, actor: str, project_id: str = "", agent_id: str = "",
              retention_days: Optional[int] = None, redis: Any = None) -> RecordScope:
    """Turn the action record on for a scope (Audit row first) and project; ``ActionRecordError`` when invalid."""
    record = get_action_scope_record()
    scope = RecordScope(scope_id=str(uuid.uuid4()), tenant_id=tenant_id, retention_days=validate_retention(retention_days),
                        project_id=(project_id or "").strip(), agent_id=(agent_id or "").strip(), created_by=actor)
    if any(s.project_id == scope.project_id and s.agent_id == scope.agent_id for s in record.list(tenant_id)):
        raise ActionRecordError("The action record is already on there; turn it off first to change how long it keeps")
    _audit(AUDIT_SCOPE_ADDED, scope, actor)
    if not record.add(scope):
        raise ActionRecordError("The action record is already on there; turn it off first to change how long it keeps")
    logger.info("action_record_scope_added", tenant_id=tenant_id, project_id=scope.project_id,
                agent_id=scope.agent_id, retention_days=scope.retention_days)
    project_after_change(tenant_id, record, redis)
    return scope


def remove_scope(tenant_id: str, scope_id: str, *, actor: str, redis: Any = None) -> Optional[RecordScope]:
    """Turn the action record off for a scope (Audit row first) and project; None when there is no such scope.

    Entries already written stay until their retention.
    """
    record = get_action_scope_record()
    scope = next((s for s in record.list(tenant_id) if s.scope_id == scope_id), None)
    if scope is None:
        return None
    _audit(AUDIT_SCOPE_REMOVED, scope, actor)
    removed = record.remove(tenant_id, scope_id)
    logger.info("action_record_scope_removed", tenant_id=tenant_id, project_id=scope.project_id,
                agent_id=scope.agent_id)
    project_after_change(tenant_id, record, redis)
    return removed


def setting_changed(tenant_id: str, *, redis: Any = None) -> None:
    """Re-project after the organization's admin data access changed (under ``off``, no content is recorded)."""
    record = get_action_scope_record()
    try:
        record.touch(tenant_id)
    except Exception as exc:
        # The projection keeps the old setting until the next change; the reconcile cannot see it.
        logger.error("action_record_touch_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
        return
    project_after_change(tenant_id, record, redis)


__all__ = [
    "AUDIT_SCOPE_ADDED", "AUDIT_SCOPE_REMOVED", "ActionRecordError", "ActionScope", "ActionScopeRecord",
    "DEFAULT_RETENTION_DAYS", "FAMILY", "MAX_RETENTION_DAYS", "MIN_RETENTION_DAYS", "PostgresActionScopeRecord",
    "OversightPolicy", "RecordScope", "actions_scope", "add_scope", "forget_cache", "get_action_scope_record",
    "policy_key", "project_action_record", "project_after_change", "projected_policy", "reconcile_action_record_projection", "record_slot", "remove_scope", "revision_key",
    "scope_for", "scopes_for_project", "setting_changed", "validate_retention",
]

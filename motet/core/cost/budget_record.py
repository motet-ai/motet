"""
Motet - Budget record: limits in the catalog, counters rebuilt from the cost record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Budgets keep two things in Valkey for the seats that check them before
    every model call, and both come back after Valkey loses them.

    - **Limits** (``catalog.budgets``, written by the API): each write moves
      the tenant's revision (family ``budget``) in the same transaction and
      is projected to ``{tenant}:budget:config:{tenant}`` at that revision
      (``records.cache.project``); ``reconcile_budget_projection`` (the
      platform worker's ``imf.catalog.project``) rebuilds what Valkey lost.
      The projected hash also holds the spend limits of the tenant's
      identity providers (``provider_limit_field``), read from
      ``catalog.identity_providers`` in the same snapshot; a provider
      change moves the same revision.
    - **Counters** (``{tenant}:budget:usage:{daily|monthly}:...``, which
      seats increment): when a tenant's marker
      ``{tenant}:budget:usage_built`` is missing, the platform worker's
      ingest, once that tenant's cost stream is drained, brings today's and
      this month's counters up to the cost record (a counter never goes
      down: after a flush the record's sum stands, while a counter that
      already holds more keeps it), and the same for the platform-key spend
      counters the provider allowance reads (all time and this month), and
      sets the marker. The ``by_provider`` counters (what each identity
      provider's people spent together) are rebuilt from the same sums.

Dependencies:
    - motet.core.records: the catalog pool, ``ProjectionOp``, ``project``, ``reconcile_projection``,
      ``rebuild_once`` (one member rebuilds a tenant's counters)
    - motet.core.cost.usage_record: the record's budget sums

Usage:
    from motet.core.cost.budget_record import get_budget_record, project_budget, rebuild_budget_counters
    get_budget_record().put("acme", {"daily_limit_usd": "10", ...})
    project_budget(redis, get_budget_record(), "acme")

Notes:
    - The revision key sits under ``{tenant}:budget:config:``, which the
      Valkey gateway makes read-only for seats.
    - A call recorded during the rebuild itself can be missed.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import product_key, tenant_key
from motet.core.records.cache import ProjectionOp, project, reconcile_projection
from motet.core.records.catalog import CatalogTable, bump_revision, family_revisions
from motet.core.records.postgres import jsonb, string_fields
from motet.core.records.rebuild import rebuild_lock_key, rebuild_once
from motet.core.records.slot import RecordSlot
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

FAMILY = "budget"
SENTINEL_KEY = product_key("catalog:projected:budget")
DAILY_TTL_SECONDS = 86400 * 7
MONTHLY_TTL_SECONDS = 86400 * 90


def config_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, f"budget:config:{tenant_id}")


def revision_key(tenant_id: str) -> str:
    """Under ``{tenant}:budget:config:``, read-only for seats."""
    return tenant_key(tenant_id, f"budget:config:{tenant_id}:rev")


def counters_marker_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "budget:usage_built")


def counter_keys(tenant_id: str, now: datetime) -> Dict[str, str]:
    """The budget counter keys for ``now``: daily and monthly, in total, by principal and by identity provider."""
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    return {
        "daily": tenant_key(tenant_id, f"budget:usage:daily:{tenant_id}:{day}"),
        "daily_by_principal": tenant_key(tenant_id, f"budget:usage:daily:{tenant_id}:{day}:by_principal"),
        "daily_by_provider": tenant_key(tenant_id, f"budget:usage:daily:{tenant_id}:{day}:by_provider"),
        "monthly": tenant_key(tenant_id, f"budget:usage:monthly:{tenant_id}:{month}"),
        "monthly_by_principal": tenant_key(tenant_id, f"budget:usage:monthly:{tenant_id}:{month}:by_principal"),
        "monthly_by_provider": tenant_key(tenant_id, f"budget:usage:monthly:{tenant_id}:{month}:by_provider"),
    }


def provider_limit_field(period: str, provider_id: str) -> str:
    """The projected hash field that holds an identity provider's ``period`` (daily, monthly) limit."""
    return f"provider_{period}_limit_usd:{provider_id}"


def by_provider(by_principal: Dict[str, float]) -> Dict[str, float]:
    """What each identity provider's people spent together, from spend keyed by principal id."""
    from motet.core.security.provider_principals import provider_id_of

    totals: Dict[str, float] = {}
    for principal_id, cost in by_principal.items():
        provider_id = provider_id_of(principal_id)
        if provider_id:
            totals[provider_id] = totals.get(provider_id, 0.0) + float(cost)
    return totals


class BudgetRecord:
    """What the budget enforcer and its projection need from the record."""

    def get(self, tenant_id: str) -> Optional[Dict[str, str]]: raise NotImplementedError
    def put(self, tenant_id: str, fields: Dict[str, str]) -> None: raise NotImplementedError
    def snapshot(self, tenant_id: str) -> Tuple[int, Optional[Dict[str, str]]]: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError


class PostgresBudgetRecord(CatalogTable, BudgetRecord):
    """``catalog.budgets`` through the catalog login."""

    def get(self, tenant_id: str) -> Optional[Dict[str, str]]:
        def _fn(cur: Any) -> Optional[Dict[str, str]]:
            cur.execute("SELECT fields FROM catalog.budgets WHERE tenant_id = %s", (tenant_id,))
            found = cur.fetchone()
            return string_fields(found[0]) if found else None

        return self.pool.run("budget_get", _fn)

    def put(self, tenant_id: str, fields: Dict[str, str]) -> None:
        def _fn(cur: Any) -> None:
            with cur.connection.transaction():
                cur.execute("INSERT INTO catalog.budgets (tenant_id, fields) VALUES (%s, %s) ON CONFLICT (tenant_id) "
                            "DO UPDATE SET fields = EXCLUDED.fields, updated_at = now()", (tenant_id, jsonb(fields)))
                bump_revision(cur, FAMILY, tenant_id)

        self.pool.run("budget_put", _fn)

    def snapshot(self, tenant_id: str) -> Tuple[int, Optional[Dict[str, str]]]:
        def _fn(cur: Any) -> Tuple[int, Optional[Dict[str, str]]]:
            with cur.connection.transaction():
                cur.execute("SELECT r.rev, b.fields FROM catalog.revisions r LEFT JOIN catalog.budgets b "
                            "ON b.tenant_id = r.owner WHERE r.family = %s AND r.owner = %s", (FAMILY, tenant_id))
                found = cur.fetchone()
                if not found:
                    return 0, None
                fields = string_fields(found[1])
                # Each identity provider's own limits ride the same projection, under their own field names.
                cur.execute("SELECT provider_id, record ->> 'daily_limit_usd', record ->> 'monthly_limit_usd' "
                            "FROM catalog.identity_providers WHERE tenant_id = %s", (tenant_id,))
                for provider_id, daily, monthly in cur.fetchall():
                    for period, limit in (("daily", daily), ("monthly", monthly)):
                        if limit:
                            fields = fields or {}
                            fields[provider_limit_field(period, str(provider_id))] = str(limit)
                return int(found[0]), fields

        return self.pool.run("budget_snapshot", _fn)

    def revisions(self) -> List[Tuple[str, int]]:
        return family_revisions(self.pool, FAMILY)


def project_budget(redis: Any, record: BudgetRecord, tenant_id: str) -> bool:
    """Project a tenant's limits at the record's revision; True when Valkey took it. Never raises."""
    try:
        revision, fields = record.snapshot(tenant_id)
        if revision <= 0:
            return False
        return project(redis, revision_key(tenant_id), revision, [ProjectionOp.hash(config_key(tenant_id), fields)])
    except Exception as exc:
        logger.error("budget_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_budget_projection(redis: Any, record: BudgetRecord, *, force: bool = False) -> Dict[str, Any]:
    """Rebuild the limits Valkey lost or holds behind the record."""
    return reconcile_projection(
        redis, label=FAMILY, sentinel_key=SENTINEL_KEY, revisions=record.revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_budget(redis, record, tenant_id), force=force,
    )


def _number(raw: Any) -> float:
    try:
        return float(redis_text(raw))
    except (TypeError, ValueError):
        return 0.0


def _merged(current: Dict[Any, Any], wanted: Dict[str, float]) -> Dict[str, str]:
    """Each field at the larger of what Valkey holds and what the record sums (a counter never goes down)."""
    held = {redis_text(k): _number(v) for k, v in current.items()}
    return {name: repr(max(value, held.get(name, 0.0))) for name, value in wanted.items()}


def rebuild_budget_counters(redis: Any, cur: Any, tenant_id: str, *, now: Optional[datetime] = None) -> bool:
    """Bring today's and this month's counters up to the cost record when the tenant's marker is missing.

    One caller rebuilds a tenant (``rebuild_once``); False when the marker
    stands or another holds the lease.
    """
    def _rebuild() -> bool:
        from motet.core.cost.usage_record import budget_sums

        moment = now or datetime.now(timezone.utc)
        sums = budget_sums(cur, tenant_id, moment)
        keys = counter_keys(tenant_id, moment)
        for period, ttl in (("daily", DAILY_TTL_SECONDS), ("monthly", MONTHLY_TTL_SECONDS)):
            totals = sums[period]
            wanted = {"cost_usd": totals["cost_usd"], "requests": float(totals["requests"]),
                      "tokens": float(totals["tokens"])}
            merged = _merged(redis.hgetall(keys[period]) or {}, wanted)
            merged["requests"] = str(int(float(merged["requests"])))
            merged["tokens"] = str(int(float(merged["tokens"])))
            breakdowns = {
                "by_principal": {p.replace(":", "_"): cost for p, cost in totals["by_principal"].items()},
                "by_provider": by_provider(totals["by_principal"]),
            }
            pipe = redis.pipeline()
            pipe.hset(keys[period], mapping=merged)
            pipe.expire(keys[period], ttl)
            for name, spent in breakdowns.items():
                if spent:
                    key = keys[f"{period}_{name}"]
                    pipe.hset(key, mapping=_merged(redis.hgetall(key) or {}, spent))
                    pipe.expire(key, ttl)
            pipe.execute()
        _rebuild_allowance_counters(redis, cur, tenant_id, moment)
        logger.info("budget_counters_rebuilt", tenant_id=tenant_id, daily_cost_usd=sums["daily"]["cost_usd"],
                    monthly_cost_usd=sums["monthly"]["cost_usd"])
        return True

    return bool(rebuild_once(redis, counters_marker_key(tenant_id), rebuild_lock_key(f"{tenant_id}:budget"),
                             _rebuild, label="budget_counters"))


def _rebuild_allowance_counters(redis: Any, cur: Any, tenant_id: str, moment: datetime) -> None:
    """Raise the platform-key spend counters (all time, this month) to the record's sums; never lower one."""
    from motet.core.audit.store import month_start
    from motet.core.cost.usage_record import platform_key_spend
    from motet.core.models.provider_policy import ALLOWANCE_TTL_SECONDS, allowance_key

    for period, since in (("once", None), ("month", month_start(moment))):
        key = allowance_key(tenant_id, period, moment)
        merged = _merged(redis.hgetall(key) or {}, {"cost_usd": platform_key_spend(cur, tenant_id, since)})
        pipe = redis.pipeline()
        pipe.hset(key, mapping=merged)
        if period != "once":
            pipe.expire(key, ALLOWANCE_TTL_SECONDS)
        pipe.execute()


record_slot: RecordSlot[BudgetRecord] = RecordSlot(PostgresBudgetRecord)
get_budget_record = record_slot.get


__all__ = [
    "BudgetRecord", "FAMILY", "PostgresBudgetRecord", "SENTINEL_KEY", "by_provider", "config_key", "counter_keys",
    "provider_limit_field",
    "counters_marker_key", "get_budget_record", "project_budget", "rebuild_budget_counters",
    "reconcile_budget_projection", "record_slot", "revision_key",
]

"""
Motet - What a model call bills

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    ``billed_usd`` for one model call: what to bill the tenant, recorded
    beside its cost in the spend record, under the tenant's effective
    provider policy.

    - On the tenant's own provider key: 0 (the provider bills the tenant).
    - On the platform's key: the cost plus the policy's markup, less what
      the allowance covers. Each platform-key call's cost is added to the
      allowance counter; the part inside the allowance is credit (billed
      0). Past it, ``bill_overage`` bills the rest, ``warn`` lets it
      through unbilled and announces ``providers.allowance_exhausted``
      when the counter crosses the allowance, ``refuse`` never gets here
      (the resolver refused the call). No allowance: everything is billed.
    - A call with no price bills nothing known (None) and counts nothing.

Dependencies:
    - motet.core.models.provider_policy: the effective policy, allowance counters
    - motet.core.workers.events: ``global_bus`` for the warning event

Usage:
    from motet.core.cost.billing import billed_usd

    billed = billed_usd(tenant_id="acme", provider="openai", key_source="platform", cost_usd=0.004)

Notes:
    - The cost tracking service calls this once per call, after pricing it.
    - Never raises: a policy or counter that cannot be read bills the cost
      with no markup and logs why.
"""

from __future__ import annotations

from typing import Optional

import structlog

logger = structlog.get_logger(__name__)

# Key sources whose provider bills the tenant directly.
_TENANT_PAID = frozenset({"tenant", "principal"})

ALLOWANCE_EXHAUSTED_EVENT = "providers.allowance_exhausted"


def _announce_exhausted(tenant_id: str, provider: str, usd: float, used: float, period: str) -> None:
    """Tell the tenant and the operator that platform-key spend passed the allowance (``warn``)."""
    try:
        from motet.core.workers.events import global_bus
        from motet.core.workers.observers import EventPriority

        for channel_tenant in (tenant_id, None):
            global_bus.publish({
                "kind": ALLOWANCE_EXHAUSTED_EVENT,
                "source": "billing",
                "priority": EventPriority.HIGH.value,
                "data": {"tenant_id": channel_tenant, "allowance_tenant_id": tenant_id, "provider": provider,
                         "allowance_usd": usd, "used_usd": round(used, 6), "period": period},
            })
    except Exception as exc:
        logger.error("provider_allowance_event_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)


def billed_usd(*, tenant_id: Optional[str], provider: str, key_source: str, cost_usd: Optional[float]) -> Optional[float]:
    """What to bill ``tenant_id`` for one call under its provider policy; None when the call has no price."""
    if key_source in _TENANT_PAID:
        return 0.0
    if cost_usd is None:
        return None
    cost = float(cost_usd)
    if not tenant_id:
        return cost
    try:
        from motet.core.models.provider_policy import add_platform_spend, effective_policy

        policy = effective_policy(tenant_id)
        rate = 1.0 + policy.markup_pct / 100.0
        allowance = policy.allowance
        if allowance is None:
            return cost * rate
        before, after = add_platform_spend(tenant_id, allowance, cost)
        covered = max(0.0, min(cost, allowance.usd - before))
        over = cost - covered
        if over <= 0:
            return 0.0
        if before < allowance.usd <= after:
            logger.warning("provider_allowance_exhausted", tenant_id=tenant_id, provider=provider,
                           allowance_usd=allowance.usd, used_usd=after, on_exhausted=allowance.on_exhausted)
            if allowance.on_exhausted == "warn":
                _announce_exhausted(tenant_id, provider, allowance.usd, after, allowance.period)
        if allowance.on_exhausted == "warn":
            return 0.0
        return over * rate
    except Exception as exc:
        logger.error("billing_policy_unavailable", tenant_id=tenant_id, provider=provider, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return cost


__all__ = ["ALLOWANCE_EXHAUSTED_EVENT", "billed_usd"]

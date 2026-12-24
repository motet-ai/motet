"""
Motet - The operator organization's compute domain

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    ``operator`` is the organization platform staff sign in to: the one
    tenant where ``motet-admin`` makes a principal a platform admin. Its
    people chat with the admin agent, so it needs what any organization
    with people needs: a catalog record, a tenant key and a ready compute
    domain, so its agent turns run on its own seat.

    ``ensure_operator_domain`` writes that domain when it is missing and
    makes sure the tenant's key exists (the migrator seeds the catalog row
    without one, and a seat cannot mint it). Its
    user grants are enforced: an admin tool's request to the platform is
    answered only for a turn whose signed grant carries ``motet-admin``,
    so the domain is never left in a mode that mints no grant. Its own
    Valkey is kept awake (the domain's ``valkey_keep_awake``): staff and
    the platform's passes reach it at any hour, and the cost is the
    platform's. An existing domain is left as it is, except a grant mode
    that is not ``enforce`` or a Valkey allowed to sleep, which are set
    back.

Dependencies:
    - motet.core.tenancy.tenant_domains: the catalog record and domain record
    - motet.core.security.encryption_service: the tenant key (minted when absent)
    - motet.core.distributed.tenant_valkeys / tenant_valkey_sleep: its Valkey, mapped and awake
    - motet.core.distributed.tenant_keys: OPERATOR_TENANT_ID

Usage:
    from motet.core.tenancy.operator import ensure_operator_domain
    ensure_operator_domain()  # at the platform worker's boot

    # In the platform container, as finish-deploy runs it; prints one
    # OPERATOR_DOMAIN_REPORT line with JSON and exits 1 on a failure:
    python -m motet.core.tenancy.operator

Notes:
    - The platform worker runs it at boot on the thread that then ensures
      each tenant's search indexes, so a fresh stack's ``operator`` gets its
      indexes and discovery catalog in the same pass.
    - It maps operator's own Valkey (``tenant_valkeys.provision_missing``)
      before it writes operator's key or domain, which live there; on a new
      stack the Valkey does not exist yet. A Valkey that sleeps is woken
      first (``tenant_valkey_sleep.wake_if_asleep``, logged as ``operator_boot``).
    - Failures are logged and never stop the worker's boot. A boot that
      fails to make the domain (a first Firecracker install, whose platform
      workers start before the host's shelf holds ``valkey.small``) leaves
      ``operator`` without one; ``finish-deploy`` runs this module once
      every seat host is ready, before it publishes or checks anything that
      needs a seat of ``operator``.
"""

from __future__ import annotations

import json
import sys
from typing import List, Optional

import structlog

from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID

logger = structlog.get_logger(__name__)

#: Admin tool requests are answered only on a verified grant, so ``operator`` always mints them.
OPERATOR_GRANT_MODE = "enforce"


def ensure_operator_domain() -> Optional[str]:
    """Create ``operator``'s catalog record and ready domain when missing; what was done, or None when nothing."""
    from motet.core.tenancy.catalog_seed import OPERATOR_SEED
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, ensure_tenant_catalog

    from motet.core.security.encryption_service import get_encryption_service

    from motet.core.distributed.tenant_valkey_sleep import wake_cause, wake_if_asleep
    from motet.core.distributed.tenant_valkeys import provision_missing

    # Its catalog record, key and domain are written to its own Valkey: on a new stack, map it first.
    failed = provision_missing([OPERATOR_TENANT_ID])["errors"]
    if failed:
        raise RuntimeError(f"operator's Valkey did not start: {failed[OPERATOR_TENANT_ID]}")
    with wake_cause("operator_boot"):
        wake_if_asleep(OPERATOR_TENANT_ID)  # a stack from before its plan kept it awake
    ensure_tenant_catalog(OPERATOR_TENANT_ID, name=OPERATOR_SEED.name)
    get_encryption_service().get_tenant_key(OPERATOR_TENANT_ID)  # mints and stores it when absent
    registry = TenantDomainRegistry()
    existing = registry.get_domain(OPERATOR_TENANT_ID)
    if existing is None:
        registry.upsert_domain(tenant_id=OPERATOR_TENANT_ID, status="ready", desired_workers=1,
                               user_grant_mode=OPERATOR_GRANT_MODE, valkey_keep_awake=True)
        logger.info("operator_domain_created", tenant_id=OPERATOR_TENANT_ID, user_grant_mode=OPERATOR_GRANT_MODE)
        return "created"
    restored = [what for what, wrong in (("grant mode", existing.user_grant_mode != OPERATOR_GRANT_MODE),
                                         ("Valkey kept awake", not existing.valkey_keep_awake)) if wrong]
    if not restored:
        return None
    registry.upsert_domain(
        tenant_id=OPERATOR_TENANT_ID, status=existing.status, tier=existing.tier,
        desired_workers=existing.desired_workers, slots_per_worker=existing.slots_per_worker,
        requests_per_minute=existing.requests_per_minute,
        user_grant_mode=OPERATOR_GRANT_MODE, valkey_keep_awake=True,
    )
    logger.warning("operator_domain_restored", tenant_id=OPERATOR_TENANT_ID, restored=restored,
                   grant_mode_was=existing.user_grant_mode or "(default)")
    return f"{' and '.join(restored)} restored"


def ensure_operator_domain_logged() -> None:
    """``ensure_operator_domain`` for a worker's boot: a failure is logged, never raised."""
    try:
        ensure_operator_domain()
    except Exception as e:
        logger.error("operator_domain_ensure_failed", tenant_id=OPERATOR_TENANT_ID, error=str(e),
                     error_type=type(e).__name__, exc_info=True)


#: The line ``main`` prints, which ``finish-deploy`` reads (``hosting.deployer.finish_deploy``).
REPORT_MARKER = "OPERATOR_DOMAIN_REPORT"


def main(argv: Optional[List[str]] = None) -> int:
    """Ensure the domain and print one ``REPORT_MARKER`` line: what was done, or the error (exit 1)."""
    del argv
    try:
        done = ensure_operator_domain()
    except Exception as exc:
        logger.error("operator_domain_ensure_failed", tenant_id=OPERATOR_TENANT_ID, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        print(f"{REPORT_MARKER} " + json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), flush=True)
        return 1
    print(f"{REPORT_MARKER} " + json.dumps({"ok": True, "done": done or ""}), flush=True)
    return 0


__all__ = ["OPERATOR_GRANT_MODE", "REPORT_MARKER", "ensure_operator_domain", "ensure_operator_domain_logged", "main"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

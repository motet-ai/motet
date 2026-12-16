"""
Motet - Stored-data migration 0034: vault-init's unread seed rows removed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    vault-init seeds only the platform credentials something reads (the
    GitHub token and the platform OAuth clients, global in the ``platform``
    tenant). Stacks it ran on earlier hold rows it wrote for the principal
    ``system_admin`` in the tenant ``default_tenant``, which is not a
    tenant. No reader opens them: the runtime reads platform provider keys
    as its own system principal, which a row owned by ``system_admin`` (or
    scoped to that tenant's project) refuses, and then takes the key from
    its configuration. This migration deletes them:

    - in home ``motet``: ``openai_api_key``, ``anthropic_api_key`` and
      ``system_config`` rows whose metadata names ``default_tenant`` and
      whose scope is not ``global`` (a global row, such as one an operator
      stored with ``scripts/update_openai_key_in_vault.py``, is read and
      kept);
    - in home ``default_tenant``, while it is not a ``catalog.tenants``
      row: every one of vault-init's seed ids (``google_api_key`` landed
      there, its Valkey invalidation refused for want of a tenant Valkey).

Dependencies:
    - motet.core.security.vault_record: PLATFORM_HOME, the record's list, get and delete
    - motet.core.security.vault_service: the platform row's copy dropped and the change announced
    - motet.core.records.catalog: whether ``default_tenant`` is a tenant

Usage:
    python -m motet.core.data_migrations plan --only 0034_vault_init_unread_seeds
    python -m motet.core.data_migrations apply --phase expand

Notes:
    - Expand phase: no build reads these rows, so nothing waits for the roll.
    - Platform data only (``reaches_tenant_valkeys=False``). A deleted
      ``motet`` row's Valkey copy is dropped (generation first) and
      ``vault.credential_changed`` published, as a vault delete does; a
      ``default_tenant`` row has no Valkey to drop.
    - The GitHub token row is left to vault-init, which rewrites a row it
      wrote under ``default_tenant`` into the platform tenant on the run
      before these migrations.
    - Report rows: one per row deleted (``vault``, ``{home}/{id}``). A
      second run finds nothing.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional

import structlog

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0034_vault_init_unread_seeds"

# The tenant and principal vault-init named before it seeded into the platform tenant.
SEED_TENANT = "default_tenant"
SEED_PRINCIPAL = "system_admin"
# Every id vault-init wrote under them.
SEED_IDS = frozenset({
    "openai_api_key", "anthropic_api_key", "google_api_key", "github_personal_token", "system_config",
})
# The ones no reader opens in the platform's home (the GitHub token is global and read).
UNREAD_PLATFORM_IDS = frozenset({"openai_api_key", "anthropic_api_key", "system_config"})


def unread_platform_row(metadata: Dict[str, Any]) -> bool:
    """True for a ``motet`` row vault-init wrote under ``default_tenant`` that no reader opens (not global)."""
    return str(metadata.get("tenant_id") or "") == SEED_TENANT and str(metadata.get("scope") or "") != "global"


def unread_seed_rows(record: Any, *, seed_tenant_exists: bool) -> List[tuple]:
    """(home, credential_id) of every unread vault-init seed row the record holds."""
    from motet.core.security.vault_record import PLATFORM_HOME

    homes = [PLATFORM_HOME] + ([] if seed_tenant_exists else [SEED_TENANT])
    found: List[tuple] = []
    for home, credential_id in record.list_ids(homes):
        if home == SEED_TENANT and credential_id in SEED_IDS:
            found.append((home, credential_id))
        elif home == PLATFORM_HOME and credential_id in UNREAD_PLATFORM_IDS:
            row = record.get(home, credential_id)
            if row is not None and unread_platform_row(row.metadata):
                found.append((home, credential_id))
    return found


def delete_unread_seed_rows(record: Any, *, apply: bool, seed_tenant_exists: bool,
                            forget: Callable[[str, str], None]) -> List[Report]:
    """Delete each unread seed row (the record's row, then ``forget(home, id)`` for a platform row)."""
    from motet.core.security.vault_record import PLATFORM_HOME

    reports: List[Report] = []
    for home, credential_id in unread_seed_rows(record, seed_tenant_exists=seed_tenant_exists):
        if apply:
            record.delete(home, credential_id)
            if home == PLATFORM_HOME:
                forget(home, credential_id)
        reports.append({"store": "vault", "key": f"{home}/{credential_id}",
                        "status": "deleted" if apply else "would_delete"})
    return reports


def _seed_tenant_exists(extra: Dict[str, Any]) -> bool:
    tenants: Optional[Iterable[str]] = extra.get("catalog_tenants")
    if tenants is None:
        from motet.core.records.catalog import catalog_pool

        def _fn(cur: Any) -> bool:
            cur.execute("SELECT 1 FROM catalog.tenants WHERE tenant_id = %s", (SEED_TENANT,))
            return cur.fetchone() is not None

        return bool((extra.get("catalog_pool") or catalog_pool()).run("data_migration_0034_tenant", _fn))
    return SEED_TENANT in set(tenants)


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """vault-init's unread seed rows; deleted when ``apply``."""
    if ctx.vault_record is None:
        return []
    extra: Dict[str, Any] = dict(ctx.extra or {})
    vault = ctx.vault_service

    def _forget(home: str, credential_id: str) -> None:
        if not vault._invalidate_row_retrying(home, credential_id):
            raise RuntimeError(f"Valkey refused to drop the vault copy of {home}/{credential_id}")
        vault._announce_change(home, credential_id, "deleted")

    reports = delete_unread_seed_rows(ctx.vault_record, apply=apply,
                                      seed_tenant_exists=_seed_tenant_exists(extra), forget=_forget)
    if reports:
        logger.info("data_migration_vault_init_unread_seeds", apply=apply, rows=[r["key"] for r in reports])
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Delete the vault rows vault-init wrote for default_tenant that no reader opens",
    run=run,
    reaches_tenant_valkeys=False,
)

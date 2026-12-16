"""
Motet - Stored-data migration 0023: conversation titles sealed in their registry rows

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A conversation registry row (``{T}:conv:{project}:{principal}``, one
    hash field per conversation, its row as JSON) holds its title sealed:
    ``title_sealed``, an envelope under the tenant's key bound to the row's
    tenant, project, principal and conversation (context
    ``conversation_title``). This migration rewrites every row still holding
    a clear ``title``: the title is sealed, the clear field dropped, and the
    change-log entry the registry would write is appended in the same
    transaction. A row with ``title_sealed`` and no ``title`` is current; a
    field that is not a JSON row is reported unreadable. The lineage and
    ownership keys under the same prefix (``conv:children:``,
    ``conv:parentage:``, ``conv:owner:``) are not registries and are skipped.

Dependencies:
    - motet.core.conversations.registry: ``seal_title`` (the registry's own sealing, with this run's encryption service)
    - motet.core.records.change_log: the row's change entry

Usage:
    python -m motet.core.data_migrations plan --only 0023_sealed_conversation_titles
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are keyed by the Valkey key and name how many rows were
      sealed. A second run finds every row current.
    - Runs in the expand phase: until a seat is rolled, a row it writes on
      the previous build carries a clear title, which the next run seals.
      A row the new build reads before this runs shows "New Chat".
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0023_sealed_conversation_titles"
# Other key families under ``{T}:conv:`` (lineage and ownership), never registry rows.
_NOT_A_REGISTRY = frozenset({"children", "parentage", "owner"})


def _row_owner(key: str) -> Optional[tuple]:
    """(tenant, project, principal) of a registry key ``{T}:conv:{project}:{principal}``, or None."""
    parts = key.split(":", 3)
    if len(parts) != 4 or parts[1] != "conv" or not all(parts) or parts[2] in _NOT_A_REGISTRY:
        return None
    return parts[0], parts[2], parts[3]


def seal_conversation_titles(redis: Any, encryption_service: Any, *, tenants: Optional[Iterable[str]] = None,
                             apply: bool) -> List[Report]:
    """Every registry row still holding a clear title is sealed; one report row per registry hash."""
    from motet.core.conversations.registry import REGISTRY_CLIENT_ID, seal_title
    from motet.core.records import change_log
    from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore

    wanted = set(tenants) if tenants else None
    store = SyncEncryptedPayloadStore(service_name=REGISTRY_CLIENT_ID, redis_client=redis,
                                      encryption_service=encryption_service)
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "conv:*", platform=True, count=1000):
        key = redis_text(raw)
        owner = _row_owner(key)
        if owner is None or redis_text(redis.type(key)) != "hash":
            continue
        tenant_id, project_id, principal_id = owner
        if wanted is not None and tenant_id not in wanted:
            continue
        rows: Dict[str, Dict[str, Any]] = {}
        unreadable: List[str] = []
        for field, value in (redis.hgetall(key) or {}).items():
            name = redis_text(field)
            try:
                row = json.loads(redis_text(value))
                if not isinstance(row, dict):
                    raise ValueError("not a JSON object")
            except ValueError:
                unreadable.append(name)
                continue
            if "title" in row:
                rows[name] = row
        if unreadable:
            reports.append({"store": "conversation_registry", "key": key, "status": UNREADABLE,
                            "reason": f"fields that are not rows: {', '.join(sorted(unreadable))}"})
        if not rows:
            if not unreadable:
                reports.append({"store": "conversation_registry", "key": key, "status": CURRENT})
            continue
        if apply:
            logical = key.split(":", 1)[1]
            pipe = redis.pipeline(transaction=True)
            for name, row in rows.items():
                stored = {k: v for k, v in row.items() if k != "title"}
                if row.get("title") is not None:
                    stored["title_sealed"] = seal_title(project_id, tenant_id, principal_id, name,
                                                        str(row["title"]), store=store)
                value = json.dumps(stored, separators=(",", ":"))
                pipe.hset(key, name, value)
                change_log.put_field(pipe, tenant_id, logical, name, value, family="conversation")
            pipe.execute()
        reports.append({"store": "conversation_registry", "key": key, "status": "sealed" if apply else "would_seal",
                        "rows": len(rows)})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every conversation registry in every tenant (or ``ctx.tenants``); clear titles sealed when ``apply``."""
    return seal_conversation_titles(ctx.redis, ctx.encryption_service, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Seal each conversation's title in its registry row (an envelope under the tenant's key)",
    run=run,
)

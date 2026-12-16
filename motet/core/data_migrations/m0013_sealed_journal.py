"""
Motet - Stored-data migration 0013: continuation journal entries sealed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A continuation journal (``{T}:cmd:journal:{command_id}``, one JSON entry
    per composition call) stores a parked call's result as an envelope
    under the tenant's key (context ``cmd_journal``, bound to the journal's
    key and the call index) in place of the clear ``payload``; an awaiting
    entry holds child ids and is unchanged. This migration seals every
    entry still carrying a ``payload``, in place (``LSET``), with the
    tenant from the key and the project from the command's continuation
    node. A journal with no such entry is current. A journal under no
    tenant prefix has no key to seal under and is reported unreadable.

Dependencies:
    - motet.core.commands.continuation: the journal's entry key and the envelope it opens
    - motet.core.security.encrypted_payload_store: the envelope

Usage:
    python -m motet.core.data_migrations plan --only 0013_sealed_journal
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are keyed by the journal key and count the entries
      sealed. A second run finds every journal current.
    - Runs in the expand phase, before the new platform starts; a journal
      flushed by the previous build during the roll is sealed by the next
      deploy's run of this migration, and until then its command fails
      closed at replay (``RecordUnreadable``), as a journal from an
      unknown format does.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, List, Optional

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0013_sealed_journal"


def seal_journal_entries(redis: Any, encryption_service: Any, *, tenants: Optional[Iterable[str]] = None,
                         apply: bool) -> List[Report]:
    """Every journal entry still carrying a clear payload is sealed in place; one report row per journal."""
    from motet.core.commands.continuation import ContinuationJournal, node_key
    from motet.core.security.encrypted_payload_store import IsolationContext, SyncEncryptedPayloadStore
    from motet.core.security.encryption_contexts import EncryptionContext

    wanted = set(tenants) if tenants else None
    store = SyncEncryptedPayloadStore(service_name="continuation", redis_client=redis,
                                      encryption_service=encryption_service)
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "cmd:journal:*", platform=True, count=1000):
        key = redis_text(raw)
        if redis_text(redis.type(key)) != "list":
            continue
        prefix, _, rest = key.partition("cmd:journal:")
        tenant_id = prefix.rstrip(":")
        command_id = rest
        if wanted is not None and tenant_id not in wanted:
            continue
        entries = [json.loads(redis_text(item)) for item in redis.lrange(key, 0, -1)]
        clear = [i for i, e in enumerate(entries) if isinstance(e, dict) and "payload" in e]
        if not clear:
            reports.append({"store": "cmd_journal", "key": key, "status": CURRENT, "entries": len(entries)})
            continue
        if not tenant_id:
            reports.append({"store": "cmd_journal", "key": key, "status": UNREADABLE,
                            "reason": "a journal with a payload needs a tenant to seal under"})
            continue
        node = {redis_text(f): redis_text(v) for f, v in (redis.hgetall(node_key(command_id, tenant_id)) or {}).items()}
        project_id = node.get("project_id") or None
        if apply:
            journal = ContinuationJournal(command_id, entries, tenant_id=tenant_id, project_id=project_id)
            pipe = redis.pipeline(transaction=True)
            for index in clear:
                entry = entries[index]
                rest_fields = {k: v for k, v in entry.items() if k != "payload"}
                rest_fields.update(store.seal_json(
                    key=journal.entry_key(index), payload=entry["payload"],
                    isolation=IsolationContext(tenant_id=tenant_id, project_id=project_id),
                    context=EncryptionContext.CMD_JOURNAL.value,
                ))
                pipe.lset(key, index, json.dumps(rest_fields))
            pipe.execute()
        reports.append({"store": "cmd_journal", "key": key, "status": "sealed" if apply else "would_seal",
                        "entries": len(entries), "sealed_entries": len(clear)})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every continuation journal in every tenant (or ``ctx.tenants``); its clear entries sealed when ``apply``."""
    return seal_journal_entries(ctx.redis, ctx.encryption_service, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Seal each continuation journal entry's payload in place (an envelope under the tenant's key)",
    run=run,
)

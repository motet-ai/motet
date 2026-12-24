"""
Motet - Stored-data migrations: the generation each tenant Valkey has had

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A stack's migration generation names what it has applied: the ids of
    the stored-data migrations in ``catalog.data_migrations`` and the
    search index schema fingerprint, hashed into one short string. A run
    over every awake tenant writes it to the platform
    (``motet:data_migrations:generation``) and stamps it on each tenant
    Valkey that has had all of it (``{T}:tenant_valkey:migrations``). A
    tenant whose stamp equals the stack's has had everything the stack
    applied; one with an older stamp or none may have pending rows in the
    record.

Dependencies:
    - motet.core.distributed.tenant_keys: tenant and platform key names
    - motet.core.distributed.plane_router: one pipeline per tenant Valkey

Usage:
    from motet.core.data_migrations.tenant_level import generation, stamp, write_stack_generation

    gen = generation(applied_ids, index_fingerprint)
    stamp(redis, ["acme", "globex"], gen)
    write_stack_generation(redis, gen)

Notes:
    - Only tenants with a Valkey of their own are stamped (the platform
      tenant's data is in the platform Valkey).
    - A tenant with a pending row is never stamped: its stamp stays behind
      the stack's until it has had what it is missing. Its catch-up
      (``catch_up.catch_up_tenant``) stamps it with the stack's generation
      (``read_stack_generation``) once nothing is left pending, and so does
      the catch-up at its wake (``at_wake``).
    - A tenant woken with a stamp equal to the stack's has nothing pending:
      the wake reads no record. So any run that records a pending row writes
      a new generation (a rerun is salted).
    - ``clear_stamp`` deletes a tenant's stamp, so its next wake reads its
      pending rows: an emergency key rotation records the re-key step that
      way.
"""

from __future__ import annotations

import hashlib
from typing import Any, Iterable, Optional

from motet.core.distributed.tenant_keys import product_key, tenant_key

TENANT_LOGICAL = "tenant_valkey:migrations"
STACK_KEY = product_key("data_migrations:generation")


def generation(applied_ids: Iterable[str], index_fingerprint: str, *, salt: str = "") -> str:
    """The generation of a stack that applied ``applied_ids`` with index schema ``index_fingerprint``.

    ``salt`` makes a run that recorded pending rows without applying a new
    migration (a rerun while tenants sleep) a new generation, so a tenant
    stamped before it is behind.
    """
    words = sorted({str(i) for i in applied_ids}) + [f"index:{index_fingerprint}"]
    if salt:
        words.append(f"salt:{salt}")
    return hashlib.sha256("\n".join(words).encode()).hexdigest()[:16]


def tenant_level_key(tenant_id: str) -> str:
    """``{T}:tenant_valkey:migrations``: the generation the tenant's Valkey has had."""
    return tenant_key(tenant_id, TENANT_LOGICAL)


def stamp(redis: Any, tenant_ids: Iterable[str], gen: str) -> int:
    """Write ``gen`` on each of ``tenant_ids``' Valkeys (one pipeline per Valkey); how many were stamped."""
    from motet.core.distributed.plane_router import pipelined_by_valkey

    keys = [tenant_level_key(t) for t in sorted({str(t) for t in tenant_ids if t})]
    if keys:
        pipelined_by_valkey(redis, keys, lambda pipe, key: pipe.set(key, gen))
    return len(keys)


def clear_stamp(redis: Any, tenant_id: str) -> None:
    """Delete the tenant's stamp: its next wake reads its pending rows from the record (an emergency key rotation
    clears it before recording its re-key step)."""
    redis.delete(tenant_level_key(tenant_id))


def read_stack_generation(redis: Any) -> Optional[str]:
    """The stack's generation, or None before a run over every tenant has written one."""
    value = redis.get(STACK_KEY)
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


def write_stack_generation(redis: Any, gen: str) -> None:
    """Record ``gen`` as the stack's generation (``motet:data_migrations:generation``)."""
    redis.set(STACK_KEY, gen)


__all__ = ["STACK_KEY", "clear_stamp", "generation", "read_stack_generation", "stamp", "tenant_level_key",
           "write_stack_generation"]

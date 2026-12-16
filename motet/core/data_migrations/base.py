"""
Motet - Stored-data migrations: the migration contract

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    What a stored-data migration is and what it is handed. A
    ``DataMigration`` has an append-only ``id``, a one-line description and
    ``run(ctx, apply)``, which returns one report row per record it looked
    at (``store``, ``key``, ``status`` and extras). ``MigrationContext``
    carries the stores a migration reaches: direct Valkey (text, and a
    binary client for hashes with binary fields), the encryption
    service, the artifact store, the vault record and service, and an
    optional tenant filter. A migration's ``phase`` (``expand`` by default,
    or ``contract``) says when a deploy runs it (``motet.core.deploy_phases``).
    ``reaches_tenant_valkeys`` says whether it reads or writes tenants' own
    Valkeys; when some of them sleep, a deploy runs such a migration over
    the awake tenants only and records the sleeping ones as pending.
    ``catch_up`` says how a tenant that slept through it gets it: ``at_wake``
    (the default: milliseconds a tenant) runs when the tenant's Valkey wakes,
    before anything reads its data; ``background`` (a per-tenant cost a
    person would feel on a first message, such as re-embedding or rewriting
    every chunk) is left to the scheduled pass, and the runtime reads the
    old format until the pass has run it for that tenant.

Dependencies:
    - dataclasses, typing
    - motet.core.deploy_phases: the phase names

Usage:
    from motet.core.data_migrations.base import DataMigration, MigrationContext

    def _run(ctx: MigrationContext, apply: bool) -> list:
        return [{"store": "memory", "key": "acme:mem:default:m1", "status": "would_reseal"}]

    MIGRATION = DataMigration(id="0002_example", description="...", run=_run)

Notes:
    - A row whose status is ``current`` changed nothing; ``unreadable``
      means the record opens under no format the migration knows, and fails
      the run unless the operator accepts it.
    - Statuses for a dry run start with ``would_``; the runner prints every
      row that is not ``current``.
    - A migration that reaches tenant Valkeys touches only ``ctx.tenants``
      when it is set: a deploy with sleeping tenants sets it to the awake
      tenants, the platform's own included.
    - An ``at_wake`` migration must not need a ``background`` one before it:
      a wake runs the tenant's pending ``at_wake`` migrations in registry
      order and skips the ``background`` ones between them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from motet.core.deploy_phases import PHASE_CONTRACT, PHASE_EXPAND, PHASES

Report = Dict[str, Any]

CURRENT = "current"
UNREADABLE = "unreadable"

# How a tenant whose Valkey slept through a migration gets it.
AT_WAKE = "at_wake"
BACKGROUND = "background"
CATCH_UPS = (AT_WAKE, BACKGROUND)


@dataclass
class MigrationContext:
    """The stores a stored-data migration reaches."""

    redis: Any
    encryption_service: Any
    # A client that returns bytes, for hashes with binary fields (vector embeddings); ``redis`` when unset.
    redis_binary: Any = None
    artifact_store: Any = None
    vault_record: Any = None
    vault_service: Any = None
    tenants: Optional[List[str]] = None
    extra: Dict[str, Any] = field(default_factory=dict)




@dataclass(frozen=True)
class DataMigration:
    """One stored-data migration: an append-only id and an idempotent run.

    ``phase`` says when a deploy runs it: ``expand`` (the default) adds or
    rewrites what the previous build can still read, before the new
    platform starts; ``contract`` removes what the previous build reads,
    once no seat runs it. ``reaches_tenant_valkeys`` is False for a
    migration that touches platform data only.
    """

    id: str
    description: str
    run: Callable[[MigrationContext, bool], List[Report]]
    phase: str = PHASE_EXPAND
    # False for a migration of platform data only (seat records, the tenant Valkey map, Postgres):
    # a sleeping tenant does not hold it back.
    reaches_tenant_valkeys: bool = True
    # ``at_wake``: a tenant that slept through it runs it when its Valkey wakes, before its data is read.
    # ``background``: only the scheduled pass runs it; the runtime reads the old format until then.
    catch_up: str = AT_WAKE

    def __post_init__(self) -> None:
        if self.phase not in PHASES:
            raise ValueError(f"data migration {self.id}: phase must be one of {PHASES}, not {self.phase!r}")
        if self.catch_up not in CATCH_UPS:
            raise ValueError(f"data migration {self.id}: catch_up must be one of {CATCH_UPS}, not {self.catch_up!r}")


__all__ = ["AT_WAKE", "BACKGROUND", "CATCH_UPS", "CURRENT", "DataMigration", "MigrationContext", "PHASES", "PHASE_CONTRACT", "PHASE_EXPAND", "Report", "UNREADABLE"]

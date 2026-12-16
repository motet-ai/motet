"""
Motet - Platform migration 0014: the seat snapshot inventory

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-07

Description:
    Creates ``catalog.seat_snapshots``: one row per copy of a warm seat
    snapshot version, on a host or in the bucket (``host_id`` empty), with
    what a wake needs (tenant, role, seat id, owner, service, instance key,
    fields, size class), its size, when the bucket took it and when the
    copy went. The seat registry's hibernated records are rebuilt from it
    when Valkey loses them; reports read it
    (``motet.core.distributed.seats.snapshot_record``).

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema only. The reconcile fills it from the hosts' shelves and the
      bucket on its first pass.
    - Gone rows are deleted after the retention (30 days by default).
"""

from alembic import op

revision = "0014_catalog_seat_snapshots"
down_revision = "0013_catalog_seat_hosts"
branch_labels = None
depends_on = None

ROLE = "catalog_rw"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.seat_snapshots (
            snapshot_id  text        NOT NULL,
            host_id      text        NOT NULL,
            alias        text        NOT NULL,
            tenant_id    text        NOT NULL,
            role         text        NOT NULL,
            seat_id      text        NOT NULL DEFAULT '',
            owner        text        NOT NULL DEFAULT '',
            service_id   text        NOT NULL DEFAULT '',
            instance_key text        NOT NULL DEFAULT '',
            fields       jsonb       NOT NULL DEFAULT '{}'::jsonb,
            size_class   text        NOT NULL DEFAULT '',
            size_bytes   bigint,
            created_at   timestamptz NOT NULL,
            pushed_at    timestamptz,
            gone_at      timestamptz,
            updated_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (snapshot_id, host_id)
        )
        """
    )
    op.execute("CREATE INDEX seat_snapshots_live_host ON catalog.seat_snapshots (host_id) WHERE gone_at IS NULL")
    op.execute("CREATE INDEX seat_snapshots_tenant_role ON catalog.seat_snapshots (tenant_id, role)")
    op.execute("CREATE INDEX seat_snapshots_alias ON catalog.seat_snapshots (alias)")
    op.execute("CREATE INDEX seat_snapshots_gone ON catalog.seat_snapshots (gone_at) WHERE gone_at IS NOT NULL")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.seat_snapshots TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.seat_snapshots")

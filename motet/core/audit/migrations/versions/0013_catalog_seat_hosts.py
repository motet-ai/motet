"""
Motet - Platform migration 0013: the seat hosts' durable record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-07

Description:
    Creates ``catalog.seat_hosts``: one row per Firecracker seat host, with
    the fields that must outlive Valkey (the URL the platform reaches its
    agent at, the operator's state, the fence) and the hardware its agent
    reports. The seat registry in Valkey stays the live copy; the platform
    worker rebuilds its host rows from this table when Valkey loses them
    (``motet.core.distributed.seats.host_record``).

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema only. The first rebuild records the hosts Valkey already has.
    - ``catalog_rw`` (the catalog login's role) reads and writes it.
"""

from alembic import op

revision = "0013_catalog_seat_hosts"
down_revision = "0012_schedules_supported_types"
branch_labels = None
depends_on = None

ROLE = "catalog_rw"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.seat_hosts (
            host_id    text        PRIMARY KEY,
            agent_url  text        NOT NULL,
            state      text        NOT NULL CHECK (state IN ('active', 'draining', 'lost')),
            fence      boolean     NOT NULL DEFAULT false,
            hardware   jsonb       NOT NULL DEFAULT '{}'::jsonb,
            added_at   timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.seat_hosts TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.seat_hosts")

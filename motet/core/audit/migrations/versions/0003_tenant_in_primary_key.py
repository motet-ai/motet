"""
Motet - Audit migration 0003: the tenant is part of a row's identity

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    The primary key of ``audit.command_events`` becomes (``created_at``,
    ``tenant_id``, ``command_id``). Events from one tenant's stream can
    then only ever create or update that tenant's rows: an event that
    names another tenant's command id and time lands in its own tenant as
    a separate row instead of rewriting the other tenant's.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - On a partitioned table the new key is created on every partition.
"""

from alembic import op

revision = "0003_tenant_in_primary_key"
down_revision = "0002_partition_function"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit.command_events DROP CONSTRAINT command_events_pkey")
    op.execute("ALTER TABLE audit.command_events ADD PRIMARY KEY (created_at, tenant_id, command_id)")


def downgrade() -> None:
    op.execute("ALTER TABLE audit.command_events DROP CONSTRAINT command_events_pkey")
    op.execute("ALTER TABLE audit.command_events ADD PRIMARY KEY (created_at, command_id)")

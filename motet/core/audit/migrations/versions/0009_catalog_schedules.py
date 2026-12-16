"""
Motet - Platform migration 0009: schedules in the catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates ``catalog.schedules``: one row per schedule, with the columns
    listings select on (tenant, motet, creator, command type, schedule
    type, status, created time) and the rest of the schedule in ``fields``
    (its sensitive fields sealed in ``_sensitive_envelope`` under the
    tenant's KEK). When each schedule is next due stays in
    Valkey (``motet:schedules:due``), which the platform worker rebuilds
    from these rows on its first check.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0009_catalog_schedules"
down_revision = "0008_catalog_bundles"
branch_labels = None
depends_on = None


ROLE = "catalog_rw"
# Fields typed as text on the schedule: a hash stored "123" comes back as a number.
_TEXT_FIELDS = ("schedule_id", "command_id", "command_type", "name", "cron_expression", "condition_expression",
                "created_by", "tenant_id", "motet_id", "target_worker_id", "worker_affinity", "last_error")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.schedules (
            schedule_id   text        PRIMARY KEY,
            tenant_id     text        NOT NULL,
            motet_id      text        NOT NULL DEFAULT '',
            created_by    text        NOT NULL DEFAULT '',
            command_type  text        NOT NULL,
            schedule_type text        NOT NULL,
            status        text        NOT NULL,
            created_at    timestamptz NOT NULL,
            fields        jsonb       NOT NULL,
            updated_at    timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX schedules_by_tenant ON catalog.schedules (tenant_id, motet_id, created_by)")
    op.execute("CREATE INDEX schedules_by_status ON catalog.schedules (status, schedule_type)")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.schedules TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.schedules")

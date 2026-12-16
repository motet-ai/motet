"""
Motet - Platform migration 0040: workspace storage

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    Creates ``audit.workspace_storage``: the held storage of each tenant's
    parked workspaces, one row per tenant and UTC day in byte-seconds,
    which the cost API reads as GiB-days; and
    ``audit.workspace_storage_samples``: each tenant's last sample (the
    bytes its parked workspaces held, and when), which the next charge
    starts from. The platform's meter writes both
    (``motet.core.cost.workspace_storage_record``).

    Same roles as ``audit.seat_usage``: the ingest role (the platform
    worker's) inserts and updates, the reader sees its tenant's day rows
    (row-level security on ``motet.tenant_id``), the admin role every
    tenant's, the retention role deletes day rows.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Not partitioned: one row per tenant holding storage per day;
      retention deletes days before the cost retention
      (``MOTET_COST_RETENTION_DAYS``).
"""

from alembic import op

revision = "0040_workspace_storage"
down_revision = "0039_principal_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit.workspace_storage (
            tenant_id    text         NOT NULL,
            day          date         NOT NULL,
            byte_seconds bigint       NOT NULL DEFAULT 0,
            updated_at   timestamptz  NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, day)
        )
        """
    )
    op.execute("CREATE INDEX workspace_storage_day ON audit.workspace_storage (day)")
    op.execute(
        """
        CREATE TABLE audit.workspace_storage_samples (
            tenant_id    text         PRIMARY KEY,
            held_bytes   bigint       NOT NULL DEFAULT 0,
            sampled_at   timestamptz  NOT NULL
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON audit.workspace_storage, audit.workspace_storage_samples "
               "TO motet_audit_ingest")
    op.execute("GRANT SELECT ON audit.workspace_storage TO motet_audit_reader, motet_audit_admin")
    op.execute("GRANT SELECT, DELETE ON audit.workspace_storage TO motet_audit_retention")
    op.execute("ALTER TABLE audit.workspace_storage ENABLE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY ingest_all ON audit.workspace_storage TO motet_audit_ingest USING (true) WITH CHECK (true)")
    op.execute(
        "CREATE POLICY reader_own_tenant ON audit.workspace_storage FOR SELECT TO motet_audit_reader "
        "USING (tenant_id = current_setting('motet.tenant_id', true))"
    )
    op.execute("CREATE POLICY admin_all_tenants ON audit.workspace_storage FOR SELECT TO motet_audit_admin USING (true)")
    op.execute("CREATE POLICY retention_all ON audit.workspace_storage TO motet_audit_retention USING (true)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit.workspace_storage_samples")
    op.execute("DROP TABLE IF EXISTS audit.workspace_storage")

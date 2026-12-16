"""
Motet - Platform migration 0015: seat usage

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-07

Description:
    Creates ``audit.seat_usage``: one row per seat run (one seat serving one
    tenant from its start or claim to its stop), keyed by (seat id, run
    start), with the tenant, role, host, size class, committed MiB, how it
    woke and how long that took, when it stopped and how. The platform
    worker's ingest writes it from each tenant's usage stream
    (``motet.core.cost.seat_usage_record``); the cost API reads seat-hours
    and GiB-hours from it.

    Same roles as ``audit.model_usage``: the ingest role inserts and
    updates (a run's stop lands on its start's row; the reconcile closes
    runs no stop reached), the reader sees its tenant's rows (row-level
    security on ``motet.tenant_id``), the admin role every tenant's, the
    retention role deletes.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Not partitioned: a few rows per seat per day; retention deletes runs
      that ended before the cost retention (``MOTET_COST_RETENTION_DAYS``).
"""

from alembic import op

revision = "0015_audit_seat_usage"
down_revision = "0014_catalog_seat_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit.seat_usage (
            seat_id      text             NOT NULL,
            started_at   timestamptz      NOT NULL,
            tenant_id    text             NOT NULL,
            role         text             NOT NULL DEFAULT '',
            host_id      text             NOT NULL DEFAULT '',
            size_class   text             NOT NULL DEFAULT '',
            mem_mib      integer          NOT NULL DEFAULT 0,
            wake         text             NOT NULL DEFAULT '',
            wake_seconds double precision,
            stopped_at   timestamptz,
            stop         text             NOT NULL DEFAULT '',
            updated_at   timestamptz      NOT NULL DEFAULT now(),
            PRIMARY KEY (seat_id, started_at)
        )
        """
    )
    op.execute("CREATE INDEX seat_usage_tenant_time ON audit.seat_usage (tenant_id, started_at DESC)")
    op.execute("CREATE INDEX seat_usage_open ON audit.seat_usage (started_at) WHERE stopped_at IS NULL")
    op.execute("CREATE INDEX seat_usage_stopped ON audit.seat_usage (stopped_at)")
    op.execute("GRANT SELECT, INSERT, UPDATE ON audit.seat_usage TO motet_audit_ingest")
    op.execute("GRANT SELECT ON audit.seat_usage TO motet_audit_reader, motet_audit_admin")
    op.execute("GRANT SELECT, DELETE ON audit.seat_usage TO motet_audit_retention")
    op.execute("ALTER TABLE audit.seat_usage ENABLE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY ingest_all ON audit.seat_usage TO motet_audit_ingest USING (true) WITH CHECK (true)")
    op.execute(
        "CREATE POLICY reader_own_tenant ON audit.seat_usage FOR SELECT TO motet_audit_reader "
        "USING (tenant_id = current_setting('motet.tenant_id', true))"
    )
    op.execute("CREATE POLICY admin_all_tenants ON audit.seat_usage FOR SELECT TO motet_audit_admin USING (true)")
    op.execute("CREATE POLICY retention_all ON audit.seat_usage TO motet_audit_retention USING (true)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit.seat_usage")

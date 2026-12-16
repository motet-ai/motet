"""
Motet - Audit migration 0002: partitions without table ownership

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    Creating a partition needs ownership of ``audit.command_events``, which
    the least-privilege ingest and retention logins do not have. This adds
    ``audit.ensure_month_partition(timestamptz)``: a SECURITY DEFINER
    function owned by the table's owner that creates the month's partition
    when missing and returns its name. Only ``motet_audit_ingest`` and
    ``motet_audit_retention`` may execute it.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - ``search_path`` is pinned on the function so a caller cannot shadow
      the objects it touches.
"""

from alembic import op

revision = "0002_partition_function"
down_revision = "0001_command_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit.ensure_month_partition(moment timestamptz) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = audit, pg_catalog, pg_temp AS $$
        DECLARE
            month_start timestamptz := date_trunc('month', moment AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
            part text := 'command_events_y' || to_char(month_start AT TIME ZONE 'UTC', 'YYYY')
                         || 'm' || to_char(month_start AT TIME ZONE 'UTC', 'MM');
        BEGIN
            IF to_regclass('audit.' || part) IS NULL THEN
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS audit.%I PARTITION OF audit.command_events FOR VALUES FROM (%L) TO (%L)',
                    part, month_start, month_start + interval '1 month');
            END IF;
            RETURN part;
        END $$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION audit.ensure_month_partition(timestamptz) FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION audit.ensure_month_partition(timestamptz) "
        "TO motet_audit_ingest, motet_audit_retention"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS audit.ensure_month_partition(timestamptz)")

"""
Motet - Audit migration 0004: dropping expired partitions without table ownership

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    Adds ``audit.drop_partitions_before(cutoff timestamptz) returns text[]``:
    a SECURITY DEFINER function owned by the table's owner that drops every
    monthly partition of ``audit.command_events`` whose month ends at or
    before ``cutoff`` and returns their names. Only
    ``motet_audit_retention`` may execute it; the retention job calls it
    with the operator's maximum retention, after deleting each tenant's
    rows older than that tenant's own retention.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Partitions are recognised by name (``command_events_yYYYYmMM``), the
      only names ``ensure_month_partition`` and migration 0001 create.
"""

from alembic import op

revision = "0004_drop_partitions_function"
down_revision = "0003_tenant_in_primary_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit.drop_partitions_before(cutoff timestamptz) RETURNS text[]
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = audit, pg_catalog, pg_temp AS $$
        DECLARE
            part record;
            month_end timestamptz;
            dropped text[] := '{}';
        BEGIN
            FOR part IN
                SELECT c.relname
                FROM pg_inherits i
                JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = 'audit.command_events'::regclass
                  AND c.relname ~ '^command_events_y[0-9]{4}m[0-9]{2}$'
                ORDER BY c.relname
            LOOP
                month_end := make_timestamptz(substring(part.relname from 17 for 4)::int,
                                              substring(part.relname from 22 for 2)::int, 1, 0, 0, 0, 'UTC')
                             + interval '1 month';
                IF month_end <= cutoff THEN
                    EXECUTE format('DROP TABLE audit.%I', part.relname);
                    dropped := array_append(dropped, part.relname::text);
                END IF;
            END LOOP;
            RETURN dropped;
        END $$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION audit.drop_partitions_before(timestamptz) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION audit.drop_partitions_before(timestamptz) TO motet_audit_retention")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS audit.drop_partitions_before(timestamptz)")

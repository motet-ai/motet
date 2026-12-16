"""
Motet - Platform migration 0010: cost history and budget limits

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates ``audit.model_usage``: one row per priced model call, ingested
    from each tenant's cost stream by the platform worker, partitioned by
    month on the call's time like ``audit.command_events`` and under the
    same roles: the ingest role inserts, the reader sees its tenant's rows
    (row-level security on ``motet.tenant_id``), the admin role sees every
    tenant's, the retention role deletes and drops partitions.

    The partition helpers become generic over the two tables
    (``audit.ensure_month_partition_of`` and
    ``audit.drop_partitions_of_before``, refusing any other table);
    ``audit.ensure_month_partition`` and ``audit.drop_partitions_before``
    keep their signatures for the command audit record.

    Creates ``catalog.budgets``: each tenant's budget limits, which the API
    writes and the platform projects to ``{tenant}:budget:config:{tenant}``
    for the seats that check them.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0010_cost_model_usage"
down_revision = "0009_catalog_schedules"
branch_labels = None
depends_on = None


PARTITIONED = ("command_events", "model_usage")


def upgrade() -> None:
    allowed = ", ".join(f"'{name}'" for name in PARTITIONED)
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION audit.ensure_month_partition_of(parent text, moment timestamptz) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = audit, pg_catalog, pg_temp AS $$
        DECLARE
            month_start timestamptz := date_trunc('month', moment AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
            part text;
        BEGIN
            IF parent NOT IN ({allowed}) THEN
                RAISE EXCEPTION 'not a partitioned audit table: %', parent;
            END IF;
            part := parent || '_y' || to_char(month_start AT TIME ZONE 'UTC', 'YYYY')
                    || 'm' || to_char(month_start AT TIME ZONE 'UTC', 'MM');
            IF to_regclass('audit.' || part) IS NULL THEN
                EXECUTE format('CREATE TABLE IF NOT EXISTS audit.%I PARTITION OF audit.%I FOR VALUES FROM (%L) TO (%L)',
                               part, parent, month_start, month_start + interval '1 month');
            END IF;
            RETURN part;
        END $$
        """
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION audit.drop_partitions_of_before(parent text, cutoff timestamptz) RETURNS text[]
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = audit, pg_catalog, pg_temp AS $$
        DECLARE
            part record;
            stamp text;
            month_end timestamptz;
            dropped text[] := '{{}}';
        BEGIN
            IF parent NOT IN ({allowed}) THEN
                RAISE EXCEPTION 'not a partitioned audit table: %', parent;
            END IF;
            FOR part IN
                SELECT c.relname
                FROM pg_inherits i
                JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = ('audit.' || parent)::regclass
                  AND c.relname ~ ('^' || parent || '_y[0-9]{{4}}m[0-9]{{2}}$')
                ORDER BY c.relname
            LOOP
                stamp := right(part.relname, 8);
                month_end := make_timestamptz(substring(stamp from 2 for 4)::int, substring(stamp from 7 for 2)::int,
                                              1, 0, 0, 0, 'UTC') + interval '1 month';
                IF month_end <= cutoff THEN
                    EXECUTE format('DROP TABLE audit.%I', part.relname);
                    dropped := array_append(dropped, part.relname::text);
                END IF;
            END LOOP;
            RETURN dropped;
        END $$
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit.ensure_month_partition(moment timestamptz) RETURNS text
        LANGUAGE sql SECURITY DEFINER SET search_path = audit, pg_catalog, pg_temp AS $$
            SELECT audit.ensure_month_partition_of('command_events', moment)
        $$
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit.drop_partitions_before(cutoff timestamptz) RETURNS text[]
        LANGUAGE sql SECURITY DEFINER SET search_path = audit, pg_catalog, pg_temp AS $$
            SELECT audit.drop_partitions_of_before('command_events', cutoff)
        $$
        """
    )
    for fn in ("ensure_month_partition_of(text, timestamptz)", "drop_partitions_of_before(text, timestamptz)"):
        op.execute(f"REVOKE ALL ON FUNCTION audit.{fn} FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION audit.ensure_month_partition_of(text, timestamptz) "
               "TO motet_audit_ingest, motet_audit_retention")
    op.execute("GRANT EXECUTE ON FUNCTION audit.drop_partitions_of_before(text, timestamptz) TO motet_audit_retention")

    op.execute(
        """
        CREATE TABLE audit.model_usage (
            created_at               timestamptz    NOT NULL,
            tenant_id                text           NOT NULL,
            event_id                 text           NOT NULL,
            principal_id             text,
            conversation_id          text,
            root_conversation_id     text,
            command_id               text,
            task_id                  text,
            provider                 text,
            model                    text,
            adapter                  text,
            api_mode                 text,
            inference_backend        text,
            prompt_tokens            bigint         NOT NULL DEFAULT 0,
            output_tokens            bigint         NOT NULL DEFAULT 0,
            cache_read_tokens        bigint         NOT NULL DEFAULT 0,
            cache_creation_tokens    bigint         NOT NULL DEFAULT 0,
            reasoning_tokens         bigint         NOT NULL DEFAULT 0,
            total_tokens             bigint         NOT NULL DEFAULT 0,
            tool_time_ms             bigint         NOT NULL DEFAULT 0,
            cost_usd                 numeric(18, 9) NOT NULL DEFAULT 0,
            full_cost_usd            numeric(18, 9) NOT NULL DEFAULT 0,
            cache_savings_usd        numeric(18, 9) NOT NULL DEFAULT 0,
            tools_enabled            boolean        NOT NULL DEFAULT false,
            builtin_tools            text,
            ingested_at              timestamptz    NOT NULL DEFAULT now(),
            PRIMARY KEY (created_at, tenant_id, event_id)
        ) PARTITION BY RANGE (created_at)
        """
    )
    op.execute("CREATE INDEX model_usage_tenant_time ON audit.model_usage (tenant_id, created_at DESC)")
    op.execute("CREATE INDEX model_usage_tenant_conversation ON audit.model_usage (tenant_id, conversation_id)")
    op.execute("CREATE INDEX model_usage_tenant_root ON audit.model_usage (tenant_id, root_conversation_id)")
    op.execute(
        """
        DO $$
        DECLARE
            month_start date;
        BEGIN
            FOR month_start IN
                SELECT generate_series(date_trunc('month', now() AT TIME ZONE 'UTC') - interval '1 month',
                                       date_trunc('month', now() AT TIME ZONE 'UTC') + interval '2 month',
                                       interval '1 month')::date
            LOOP
                PERFORM audit.ensure_month_partition_of('model_usage', month_start::timestamp AT TIME ZONE 'UTC');
            END LOOP;
        END $$
        """
    )
    op.execute("GRANT SELECT, INSERT ON audit.model_usage TO motet_audit_ingest")
    op.execute("GRANT SELECT ON audit.model_usage TO motet_audit_reader, motet_audit_admin")
    op.execute("GRANT SELECT, DELETE ON audit.model_usage TO motet_audit_retention")
    op.execute("ALTER TABLE audit.model_usage ENABLE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY ingest_all ON audit.model_usage TO motet_audit_ingest USING (true) WITH CHECK (true)")
    op.execute(
        "CREATE POLICY reader_own_tenant ON audit.model_usage FOR SELECT TO motet_audit_reader "
        "USING (tenant_id = current_setting('motet.tenant_id', true))"
    )
    op.execute("CREATE POLICY admin_all_tenants ON audit.model_usage FOR SELECT TO motet_audit_admin USING (true)")
    op.execute("CREATE POLICY retention_all ON audit.model_usage TO motet_audit_retention USING (true)")

    op.execute(
        """
        CREATE TABLE catalog.budgets (
            tenant_id  text        PRIMARY KEY,
            fields     jsonb       NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.budgets TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.budgets")
    op.execute("DROP TABLE IF EXISTS audit.model_usage")

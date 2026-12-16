"""
Motet - Audit migration 0001: the command audit record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    Creates schema ``audit`` with ``audit.command_events``: one row per
    command, primary key (``created_at``, ``command_id``), range
    partitioned by month on ``created_at``, with partitions from last
    month to two months ahead (the ingest consumer adds later ones as rows
    need them). Indexes serve reads by tenant and time, by principal, by
    command type, and the parent lookup that fills a child's root.

    Row-level security is on. Four NOLOGIN roles carry the access, each by
    its own policy: ``motet_audit_ingest`` (insert and update rows),
    ``motet_audit_reader`` (select rows of the tenant in the
    ``motet.tenant_id`` setting), ``motet_audit_admin`` (select every
    tenant), ``motet_audit_retention`` (select and delete). The table
    owner (the migrator's login) is not subject to the policies. Login
    users are granted these roles by the deployment.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - ``audit.status_rank`` orders statuses so an upsert only moves a row
      forward: dispatched < started < suspended < completed, failed,
      cancelled.
"""

from alembic import op

revision = "0001_command_events"
down_revision = None
branch_labels = None
depends_on = None

ROLES = ("motet_audit_ingest", "motet_audit_reader", "motet_audit_admin", "motet_audit_retention")


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS audit")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit.status_rank(status text) RETURNS integer
        LANGUAGE sql IMMUTABLE AS $$
            SELECT CASE status
                WHEN 'dispatched' THEN 1
                WHEN 'started' THEN 2
                WHEN 'suspended' THEN 3
                WHEN 'completed' THEN 4
                WHEN 'failed' THEN 4
                WHEN 'cancelled' THEN 4
                ELSE 0 END
        $$
        """
    )
    op.execute(
        """
        CREATE TABLE audit.command_events (
            created_at        timestamptz NOT NULL,
            command_id        text        NOT NULL,
            command_type      text,
            task_id           text,
            root_command_id   text,
            parent_command_id text,
            conversation_id   text,
            tenant_id         text        NOT NULL,
            principal_id      text,
            motet_id          text,
            grant_jti         text,
            worker_id         text,
            seat_kind         text,
            bundle_id         text,
            bundle_version    text,
            agent_id          text,
            model_provider    text,
            model_name        text,
            dispatched_at     timestamptz,
            started_at        timestamptz,
            finished_at       timestamptz,
            duration_ms       bigint,
            status            text        NOT NULL,
            resume_epoch      integer,
            error_class       text,
            cost_usd          numeric(14, 6),
            input_tokens      bigint,
            output_tokens     bigint,
            recorded_by       text[]      NOT NULL DEFAULT '{}',
            ingested_at       timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (created_at, command_id)
        ) PARTITION BY RANGE (created_at)
        """
    )
    op.execute("CREATE INDEX command_events_tenant_time ON audit.command_events (tenant_id, created_at DESC)")
    op.execute(
        "CREATE INDEX command_events_tenant_principal_time ON audit.command_events "
        "(tenant_id, principal_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX command_events_tenant_type_time ON audit.command_events "
        "(tenant_id, command_type, created_at DESC)"
    )
    op.execute("CREATE INDEX command_events_command_id ON audit.command_events (command_id)")
    op.execute(
        """
        DO $$
        DECLARE
            month_start date;
        BEGIN
            FOR month_start IN
                SELECT generate_series(
                    date_trunc('month', now() AT TIME ZONE 'UTC') - interval '1 month',
                    date_trunc('month', now() AT TIME ZONE 'UTC') + interval '2 month',
                    interval '1 month')::date
            LOOP
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS audit.%I PARTITION OF audit.command_events '
                    'FOR VALUES FROM (%L) TO (%L)',
                    'command_events_y' || to_char(month_start, 'YYYY') || 'm' || to_char(month_start, 'MM'),
                    (month_start::timestamp AT TIME ZONE 'UTC'),
                    ((month_start + interval '1 month')::timestamp AT TIME ZONE 'UTC'));
            END LOOP;
        END $$
        """
    )
    for role in ROLES:
        op.execute(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
            f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"
        )
        op.execute(f"GRANT USAGE ON SCHEMA audit TO {role}")
    op.execute("GRANT EXECUTE ON FUNCTION audit.status_rank(text) TO motet_audit_ingest")
    op.execute("GRANT SELECT, INSERT, UPDATE ON audit.command_events TO motet_audit_ingest")
    op.execute("GRANT SELECT ON audit.command_events TO motet_audit_reader, motet_audit_admin")
    op.execute("GRANT SELECT, DELETE ON audit.command_events TO motet_audit_retention")
    op.execute("ALTER TABLE audit.command_events ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY ingest_all ON audit.command_events TO motet_audit_ingest USING (true) WITH CHECK (true)"
    )
    op.execute(
        "CREATE POLICY reader_own_tenant ON audit.command_events FOR SELECT TO motet_audit_reader "
        "USING (tenant_id = current_setting('motet.tenant_id', true))"
    )
    op.execute("CREATE POLICY admin_all_tenants ON audit.command_events FOR SELECT TO motet_audit_admin USING (true)")
    op.execute("CREATE POLICY retention_all ON audit.command_events TO motet_audit_retention USING (true)")


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS audit CASCADE")

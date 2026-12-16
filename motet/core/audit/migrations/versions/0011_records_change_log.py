"""
Motet - Platform migration 0011: the change log of tenants' live data

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates schema ``records`` with ``records.kv``: per tenant, the newest
    change of each key the tenants' live data holds in Valkey (memory items,
    transcripts, memory vectors, conversation records), keyed by (tenant,
    key, member). A row holds the value as Valkey holds it (a memory item
    still sealed), its kind, the index entries of a memory item, its expiry,
    the version it was written at (the change stream's entry id), and
    ``deleted`` for a tombstone. ``conversation_id`` and ``sequence`` are
    set for a transcript row, so a rebuild can restore each conversation's
    transcript counter.

    The ingest role writes and reads it (the platform worker's ingest and
    rebuild, and a tenant delete); the retention role deletes old
    tombstones and expired rows.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0011_records_change_log"
down_revision = "0010_cost_model_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS records")
    op.execute(
        """
        CREATE TABLE records.kv (
            tenant_id       text        NOT NULL,
            key             text        NOT NULL,
            member          text        NOT NULL DEFAULT '',
            family          text        NOT NULL,
            kind            text        NOT NULL,
            deleted         boolean     NOT NULL DEFAULT false,
            value           jsonb,
            b64             text        NOT NULL DEFAULT '',
            indexes         jsonb,
            expires_at      timestamptz,
            conversation_id text,
            sequence        bigint,
            version_ms      bigint      NOT NULL,
            version_seq     bigint      NOT NULL,
            updated_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, key, member)
        )
        """
    )
    op.execute("CREATE INDEX kv_tenant_conversation ON records.kv (tenant_id, conversation_id) "
               "WHERE conversation_id IS NOT NULL")
    op.execute("CREATE INDEX kv_tombstones ON records.kv (updated_at) WHERE deleted")
    op.execute("CREATE INDEX kv_expiring ON records.kv (expires_at) WHERE expires_at IS NOT NULL")
    op.execute("GRANT USAGE ON SCHEMA records TO motet_audit_ingest, motet_audit_retention")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON records.kv TO motet_audit_ingest")
    op.execute("GRANT SELECT, DELETE ON records.kv TO motet_audit_retention")


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS records CASCADE")

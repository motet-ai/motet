"""
Motet - Platform migration 0051: the change log partitioned by tenant, with conversations and vectors in columns

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Rebuilds ``records.kv`` as a table hash-partitioned by ``tenant_id``
    into ``PARTITIONS`` partitions (``records.kv_p00`` .. ``kv_p31``), with
    the same columns and keys plus ``embedding`` (bytea): a vector row's
    vector, as Valkey holds it (float32), in a column of its own instead of
    inside the row's ``value``. Every row of the old table is copied once:

    - a vector row's ``embedding`` field leaves ``value`` and ``b64`` for
      the column;
    - a memory row with no ``conversation_id`` takes the conversation its
      own index entries name (``mem:<project>:conversation:<id>:idx``);
    - a vector row with no ``conversation_id`` takes its row's
      ``conversation_id`` field ("none" or empty: none).

    Then the old table is dropped. The ingest and retention roles keep the
    grants they had.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - On the ``expand`` branch: the previous build's ingest writes the same
      columns into the new table (``ON CONFLICT (tenant_id, key, member)``
      resolves on the partitioned primary key). A vector row that build
      writes keeps its vector in ``value``, as that build reads it.
    - The copy runs in the migration's transaction: the ingest waits for
      it (changes stay queued in the tenants' streams).
"""

from alembic import op

revision = "0051_records_kv_partitioned"
down_revision = "0050_project_workflow_sharing"
branch_labels = None
depends_on = None

PARTITIONS = 32

_COLUMNS = ("tenant_id, key, member, family, kind, deleted, value, b64, indexes, expires_at, conversation_id, "
            "sequence, version_ms, version_seq, updated_at")

# A vector row whose ``embedding`` field is logged as bytes (base64, named in ``b64``).
_VECTOR_HASH = ("o.family = 'vector' AND o.kind = 'hash' AND o.value ? 'embedding' "
                "AND position(',embedding,' IN ',' || o.b64 || ',') > 0")


def upgrade() -> None:
    op.execute("ALTER TABLE records.kv RENAME TO kv_unpartitioned")
    op.execute("ALTER TABLE records.kv_unpartitioned RENAME CONSTRAINT kv_pkey TO kv_unpartitioned_pkey")
    for index in ("kv_tenant_conversation", "kv_tombstones", "kv_expiring"):
        op.execute(f"ALTER INDEX records.{index} RENAME TO {index}_unpartitioned")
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
            embedding       bytea,
            CONSTRAINT kv_pkey PRIMARY KEY (tenant_id, key, member)
        ) PARTITION BY HASH (tenant_id)
        """
    )
    for remainder in range(PARTITIONS):
        op.execute(f"CREATE TABLE records.kv_p{remainder:02d} PARTITION OF records.kv "
                   f"FOR VALUES WITH (MODULUS {PARTITIONS}, REMAINDER {remainder})")
    # Straight to the driver: SQLAlchemy would read the patterns' ``:idx`` as a bind parameter.
    op.get_bind().exec_driver_sql(
        f"""
        INSERT INTO records.kv ({_COLUMNS}, embedding)
        SELECT o.tenant_id, o.key, o.member, o.family, o.kind, o.deleted,
               CASE WHEN {_VECTOR_HASH} THEN o.value - 'embedding' ELSE o.value END,
               CASE WHEN {_VECTOR_HASH}
                    THEN array_to_string(array_remove(string_to_array(o.b64, ','), 'embedding'), ',')
                    ELSE o.b64 END,
               o.indexes, o.expires_at,
               COALESCE(
                   o.conversation_id,
                   CASE WHEN o.family = 'memory' AND o.kind = 'hash' AND jsonb_typeof(o.indexes) = 'array' THEN
                            (SELECT substring(e->>0 FROM '^mem:[^:]+:conversation:(.+):idx$')
                               FROM jsonb_array_elements(o.indexes) e
                              WHERE e->>0 ~ '^mem:[^:]+:conversation:.+:idx$' LIMIT 1)
                        WHEN o.family = 'vector' AND o.kind = 'hash' AND o.value ? 'conversation_id' THEN
                            NULLIF(NULLIF(
                                CASE WHEN position(',conversation_id,' IN ',' || o.b64 || ',') > 0
                                     THEN convert_from(decode(o.value->>'conversation_id', 'base64'), 'UTF8')
                                     ELSE o.value->>'conversation_id' END,
                                ''), 'none')
                   END),
               o.sequence, o.version_ms, o.version_seq, o.updated_at,
               CASE WHEN {_VECTOR_HASH} THEN decode(o.value->>'embedding', 'base64') END
          FROM records.kv_unpartitioned o
        """
    )
    op.execute("DROP TABLE records.kv_unpartitioned")
    op.execute("CREATE INDEX kv_tenant_conversation ON records.kv (tenant_id, conversation_id) "
               "WHERE conversation_id IS NOT NULL")
    op.execute("CREATE INDEX kv_tombstones ON records.kv (updated_at) WHERE deleted")
    op.execute("CREATE INDEX kv_expiring ON records.kv (expires_at) WHERE expires_at IS NOT NULL")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON records.kv TO motet_audit_ingest")
    op.execute("GRANT SELECT, DELETE ON records.kv TO motet_audit_retention")


def downgrade() -> None:
    op.execute("ALTER TABLE records.kv RENAME TO kv_partitioned")
    op.execute("ALTER TABLE records.kv_partitioned RENAME CONSTRAINT kv_pkey TO kv_partitioned_pkey")
    for index in ("kv_tenant_conversation", "kv_tombstones", "kv_expiring"):
        op.execute(f"ALTER INDEX records.{index} RENAME TO {index}_partitioned")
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
            CONSTRAINT kv_pkey PRIMARY KEY (tenant_id, key, member)
        )
        """
    )
    # Straight to the driver: SQLAlchemy would read the patterns' ``:idx`` as a bind parameter.
    op.get_bind().exec_driver_sql(
        f"""
        INSERT INTO records.kv ({_COLUMNS})
        SELECT p.tenant_id, p.key, p.member, p.family, p.kind, p.deleted,
               CASE WHEN p.embedding IS NULL THEN p.value
                    ELSE p.value || jsonb_build_object('embedding', translate(encode(p.embedding, 'base64'), E'\n', '')) END,
               CASE WHEN p.embedding IS NULL THEN p.b64
                    ELSE concat_ws(',', NULLIF(p.b64, ''), 'embedding') END,
               p.indexes, p.expires_at,
               CASE WHEN p.sequence IS NULL THEN NULL ELSE p.conversation_id END,
               p.sequence, p.version_ms, p.version_seq, p.updated_at
          FROM records.kv_partitioned p
        """
    )
    op.execute("DROP TABLE records.kv_partitioned")
    op.execute("CREATE INDEX kv_tenant_conversation ON records.kv (tenant_id, conversation_id) "
               "WHERE conversation_id IS NOT NULL")
    op.execute("CREATE INDEX kv_tombstones ON records.kv (updated_at) WHERE deleted")
    op.execute("CREATE INDEX kv_expiring ON records.kv (expires_at) WHERE expires_at IS NOT NULL")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON records.kv TO motet_audit_ingest")
    op.execute("GRANT SELECT, DELETE ON records.kv TO motet_audit_retention")

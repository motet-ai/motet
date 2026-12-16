"""
Motet - Platform migration 0006: the catalog schema and service accounts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates schema ``catalog`` and its NOLOGIN role ``catalog_rw`` (select,
    insert, update and delete on the schema's tables, now and in later
    migrations), granted by the migrator to the ``motet_catalog_service``
    login when ``MOTET_CATALOG_DB_PASSWORD`` is set.

    Creates ``catalog.service_accounts``: one row per token reference
    (``sah_*``), with the tenant, motet, name, the account's hash fields
    (``fields``, strings as Valkey holds them), ``created_at``,
    ``expires_at`` and ``revoked_at``.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0006_catalog_service_accounts"
down_revision = "0005_vault_credentials"
branch_labels = None
depends_on = None


ROLE = "catalog_rw"


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS catalog")
    op.execute(
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') "
        f"THEN CREATE ROLE {ROLE} NOLOGIN; END IF; END $$"
    )
    op.execute(f"GRANT USAGE ON SCHEMA catalog TO {ROLE}")
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA catalog GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {ROLE}")
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA catalog GRANT USAGE, SELECT ON SEQUENCES TO {ROLE}")
    op.execute(
        """
        CREATE TABLE catalog.service_accounts (
            ref         text        PRIMARY KEY,
            tenant_id   text        NOT NULL,
            motet_id    text,
            name        text        NOT NULL,
            fields      jsonb       NOT NULL,
            created_at  timestamptz NOT NULL,
            expires_at  timestamptz NOT NULL,
            revoked_at  timestamptz,
            updated_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX service_accounts_by_tenant ON catalog.service_accounts (tenant_id, motet_id)")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.service_accounts TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.service_accounts")

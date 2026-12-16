"""
Motet - Platform migration 0005: the vault's rows in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates schema ``vault`` with ``vault.credentials``: one row per vault
    credential, primary key (``home``, ``credential_id``), where ``home`` is
    the first segment of the row's Valkey keys (a tenant id, or ``motet``
    for the platform's rows). A row holds what Valkey holds for it: the
    Fernet ciphertext (``encrypted_data``) and the metadata hash's string
    fields (``metadata``), plus ``expires_at`` and timestamps. An index on
    (``credential_id``, ``updated_at``) serves the locator.

    One NOLOGIN role, ``motet_vault_rw``, may select, insert, update and
    delete rows of that table and nothing else; the migrator grants it to
    the ``motet_vault_service`` login when ``MOTET_VAULT_DB_PASSWORD`` is
    set.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0005_vault_credentials"
down_revision = "0004_drop_partitions_function"
branch_labels = None
depends_on = None

ROLE = "motet_vault_rw"


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS vault")
    op.execute(
        """
        CREATE TABLE vault.credentials (
            home            text        NOT NULL,
            credential_id   text        NOT NULL,
            encrypted_data  text        NOT NULL,
            metadata        jsonb       NOT NULL,
            expires_at      timestamptz,
            created_at      timestamptz NOT NULL DEFAULT now(),
            updated_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (home, credential_id)
        )
        """
    )
    op.execute("CREATE INDEX credentials_by_id ON vault.credentials (credential_id, updated_at DESC)")
    op.execute(
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') "
        f"THEN CREATE ROLE {ROLE} NOLOGIN; END IF; END $$"
    )
    op.execute(f"GRANT USAGE ON SCHEMA vault TO {ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON vault.credentials TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS vault CASCADE")

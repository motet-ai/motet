"""
Motet - Platform migration 0018: the principal directory

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    Creates ``catalog.principals``: one row per tenant and principal the API
    has authenticated, with the display name and email the identity
    provider sent, so Manage can show a person where the audit and cost
    records hold only an id. The API writes it when it authenticates a
    request (at most every few minutes per principal, and at once when the
    name or email changes) and reads it for its tenant-scoped lookups.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as the other catalog tables (``catalog_rw``).
    - Deleting a tenant deletes its rows (``tenant_purge``).
"""

from alembic import op

revision = "0018_catalog_principals"
down_revision = "0017_catalog_provider_policies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.principals (
            tenant_id     text        NOT NULL,
            principal_id  text        NOT NULL,
            display_name  text        NOT NULL DEFAULT '',
            email         text        NOT NULL DEFAULT '',
            first_seen_at timestamptz NOT NULL DEFAULT now(),
            last_seen_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, principal_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.principals TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.principals")

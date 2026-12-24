"""
Motet - Catalog migration: principal cut-offs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Adds ``catalog.principal_cutoffs``: one row per organization and
    principal the API refuses whatever credential they hold. ``disabled``
    refuses every credential; ``revoked_before`` refuses the tokens issued
    before it. A row that is not disabled is dropped once no token that
    old can still be alive, found through the partial index on
    ``revoked_before``. A row goes with its tenant (``ON DELETE CASCADE``).

    An additive change on the ``expand`` branch: the previous build reads
    nothing of it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - Only the API reads and writes the table
      (``motet.core.security.principal_cutoffs``), one row by its key
      through a short per-process cache; no seat reads it and it has no
      projection.
"""

from alembic import op

revision = "0054_principal_cutoffs"
down_revision = "0053_identity_providers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS catalog.principal_cutoffs ("
        "tenant_id text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE, "
        "principal_id text NOT NULL, "
        "disabled boolean NOT NULL DEFAULT false, "
        "revoked_before timestamptz, "
        "changed_at timestamptz NOT NULL DEFAULT now(), "
        "changed_by text NOT NULL DEFAULT '', "
        "PRIMARY KEY (tenant_id, principal_id))"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS principal_cutoffs_revoked_before ON catalog.principal_cutoffs (revoked_before) "
        "WHERE NOT disabled"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.principal_cutoffs TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.principal_cutoffs")

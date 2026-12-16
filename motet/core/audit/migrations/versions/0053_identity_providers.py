"""
Motet - Catalog migration: an organization's identity providers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Adds ``catalog.identity_providers``: one row per identity provider an
    organization trusts to sign its people in. The issuer is a column (it
    is how a request's token finds its provider, and it is unique in the
    organization); the rest of the record is JSON (keys, audiences,
    project, surfaces, origins, limits). A row goes with its tenant
    (``ON DELETE CASCADE``).

    ``catalog.principals`` gains ``provider``: the identity provider that
    vouched for the person, empty for everyone the stack's own sign-in or
    a service account authenticated.

    An additive change on the ``expand`` branch: the previous build reads
    neither.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - Only the API reads the table (``motet.core.security.identity_providers``),
      through a short per-process cache; no seat reads it and it has no
      projection.
"""

from alembic import op

revision = "0053_identity_providers"
down_revision = "0052_records_kv_vector_column"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS catalog.identity_providers ("
        "tenant_id text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE, "
        "provider_id text NOT NULL, "
        "issuer text NOT NULL, "
        "record jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "disabled_at timestamptz, "
        "created_by text NOT NULL DEFAULT '', "
        "created_at timestamptz NOT NULL DEFAULT now(), "
        "updated_at timestamptz NOT NULL DEFAULT now(), "
        "PRIMARY KEY (tenant_id, provider_id), "
        "UNIQUE (tenant_id, issuer))"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.identity_providers TO catalog_rw")
    op.execute("ALTER TABLE catalog.principals ADD COLUMN IF NOT EXISTS provider text NOT NULL DEFAULT ''")


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.principals DROP COLUMN IF EXISTS provider")
    op.execute("DROP TABLE IF EXISTS catalog.identity_providers")

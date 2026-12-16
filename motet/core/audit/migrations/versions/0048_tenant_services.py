"""
Motet - Catalog migration: an organization's record of its Lockbox services

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Adds ``catalog.tenant_services``: one row per service an organization
    keeps a record of, holding the record as JSON (its narrowing of a
    platform service, and later its own definition and revision), who
    changed it last and when. A row goes with its tenant (``ON DELETE
    CASCADE``). An additive change on the ``expand`` branch: the previous
    build never reads the table.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The tenant projection writes every row to
      ``{tenant}:tenant:catalog_services`` (service id to the record),
      which the tenant's worker seats read
      (``motet.core.security.lockbox_services``).
    - A write moves the tenant's revision in ``catalog.revisions`` in the
      same transaction, as every tenant catalog write does.
"""

from alembic import op

revision = "0048_tenant_services"
down_revision = "0047_project_agent_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS catalog.tenant_services ("
        "tenant_id text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE, "
        "service_id text NOT NULL, "
        "record jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "updated_by text NOT NULL DEFAULT '', "
        "updated_at timestamptz NOT NULL DEFAULT now(), "
        "PRIMARY KEY (tenant_id, service_id))"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.tenant_services TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.tenant_services")

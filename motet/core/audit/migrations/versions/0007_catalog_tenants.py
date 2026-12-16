"""
Motet - Platform migration 0007: tenants, Motets and compute domains in the catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates the tenant catalog tables in schema ``catalog``:

    - ``catalog.tenants``: one row per tenant (name, status, description,
      ISO ``created_at`` / ``updated_at`` strings as the registry writes them).
    - ``catalog.motets``: one row per Motet (environment) under a tenant;
      deleting the tenant deletes them.
    - ``catalog.tenant_domains``: one row per tenant compute domain, its
      fields (strings, as the Valkey projection holds them) in ``fields``.
    - ``catalog.revisions``: per family and owner, the revision every write
      bumps in the same transaction; the Valkey projection is applied at it.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0007_catalog_tenants"
down_revision = "0006_catalog_service_accounts"
branch_labels = None
depends_on = None


ROLE = "catalog_rw"
TABLES = ("tenants", "motets", "tenant_domains", "revisions")
_DOMAIN_DROPPED = ("catalog_version", "warm_checkout_count")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.tenants (
            tenant_id   text PRIMARY KEY,
            name        text NOT NULL,
            status      text NOT NULL,
            description text NOT NULL DEFAULT '',
            created_at  text NOT NULL,
            updated_at  text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.motets (
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            motet_id    text NOT NULL,
            name        text NOT NULL,
            status      text NOT NULL,
            description text NOT NULL DEFAULT '',
            created_at  text NOT NULL,
            updated_at  text NOT NULL,
            PRIMARY KEY (tenant_id, motet_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.tenant_domains (
            tenant_id  text        PRIMARY KEY,
            fields     jsonb       NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.revisions (
            family text   NOT NULL,
            owner  text   NOT NULL,
            rev    bigint NOT NULL,
            PRIMARY KEY (family, owner)
        )
        """
    )
    for table in TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.{table} TO {ROLE}")


def downgrade() -> None:
    for table in ("revisions", "tenant_domains", "motets", "tenants"):
        op.execute(f"DROP TABLE IF EXISTS catalog.{table}")

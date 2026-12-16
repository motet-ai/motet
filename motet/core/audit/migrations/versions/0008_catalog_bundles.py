"""
Motet - Platform migration 0008: the bundle registries in the catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Creates the bundle registry tables in schema ``catalog``, one owner
    (a tenant, or ``platform``) per row:

    - ``bundle_packages``: package versions (the record, ``published_at``).
    - ``bundle_installs``: the version of each bundle an owner runs.
    - ``bundle_history``: every install, upgrade, uninstall and withdrawal,
      append-only.
    - ``bundle_withdrawn``: versions a publisher withdrew.
    - ``bundle_images``: a publisher's hosted bundle images by content key,
      with their latest audit.
    - ``bundle_names``: names an owner declined (``declined``) and names
      whose code runs on its bundle workers (``hosted``).
    - ``bundle_claims``: what a publisher publishes each name from.
    - ``bundle_publishers``: owners that have published.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema and roles only; the migration reads no other store.
"""

from alembic import op

revision = "0008_catalog_bundles"
down_revision = "0007_catalog_tenants"
branch_labels = None
depends_on = None


ROLE = "catalog_rw"
TABLES = ("bundle_packages", "bundle_installs", "bundle_history", "bundle_withdrawn", "bundle_images",
          "bundle_names", "bundle_claims", "bundle_publishers")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.bundle_packages (
            owner          text             NOT NULL,
            name           text             NOT NULL,
            bundle_version text             NOT NULL,
            record         jsonb            NOT NULL,
            published_at   double precision NOT NULL,
            PRIMARY KEY (owner, name, bundle_version)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.bundle_installs (
            owner  text  NOT NULL,
            name   text  NOT NULL,
            record jsonb NOT NULL,
            PRIMARY KEY (owner, name)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.bundle_history (
            id    bigserial        PRIMARY KEY,
            owner text             NOT NULL,
            name  text             NOT NULL,
            at    double precision NOT NULL,
            entry jsonb            NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX bundle_history_by_owner ON catalog.bundle_history (owner, name, id)")
    op.execute(
        """
        CREATE TABLE catalog.bundle_withdrawn (
            publisher      text  NOT NULL,
            name           text  NOT NULL,
            bundle_version text  NOT NULL,
            entry          jsonb NOT NULL,
            PRIMARY KEY (publisher, name, bundle_version)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.bundle_images (
            owner       text  NOT NULL,
            content_key text  NOT NULL,
            entry       jsonb NOT NULL,
            PRIMARY KEY (owner, content_key)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.bundle_names (
            owner text NOT NULL,
            kind  text NOT NULL CHECK (kind IN ('declined', 'hosted')),
            name  text NOT NULL,
            PRIMARY KEY (owner, kind, name)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.bundle_claims (
            publisher          text NOT NULL,
            name               text NOT NULL,
            source_fingerprint text NOT NULL,
            PRIMARY KEY (publisher, name)
        )
        """
    )
    op.execute("CREATE TABLE catalog.bundle_publishers (owner text PRIMARY KEY)")
    for table in TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.{table} TO {ROLE}")
    op.execute(f"GRANT USAGE, SELECT ON SEQUENCE catalog.bundle_history_id_seq TO {ROLE}")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS catalog.{table}")

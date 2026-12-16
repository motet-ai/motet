"""
Motet - Platform migration 0017: provider policies

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    Creates ``catalog.provider_policies``: who may use the platform's model
    provider keys and on what terms. The row for ``platform`` is the
    default every tenant inherits; a tenant's row overrides it field by
    field (per provider ``platform_fallback``, the allowance on
    platform-paid spend, the markup) and holds the tenant's own
    tightening (``own_keys_only``). The API writes it and moves the
    ``provider_policy`` revision; the platform projects each tenant's
    effective policy to Valkey for its seats.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as ``catalog.budgets`` (``catalog_rw``).
"""

from alembic import op

revision = "0017_catalog_provider_policies"
down_revision = "0016_model_usage_key_source"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.provider_policies (
            tenant_id  text        PRIMARY KEY,
            policy     jsonb       NOT NULL,
            updated_by text        NOT NULL DEFAULT '',
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.provider_policies TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.provider_policies")

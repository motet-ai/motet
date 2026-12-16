"""
Motet - Platform migration 0016: whose key paid, and what to bill

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    ``audit.model_usage`` gains ``key_source`` (``principal``, ``tenant`` or
    ``platform``: whose provider key paid for the call) and ``billed_usd``
    (what to bill the tenant for it: 0 on its own key; cost plus the
    provider policy's markup, less its allowance, on the platform's). The
    money columns become nullable, so a call with no price (no catalog or
    tenant price for the model) is recorded with its tokens and a null
    cost: unknown, not free.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Rows written before this migration were paid by the platform's keys;
      the column default records them as ``platform``.
    - Altering the partitioned parent alters every partition.
"""

from alembic import op

revision = "0016_model_usage_key_source"
down_revision = "0015_audit_seat_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE audit.model_usage
            ADD COLUMN key_source text NOT NULL DEFAULT 'platform',
            ADD COLUMN billed_usd numeric(18, 9),
            ALTER COLUMN cost_usd DROP NOT NULL,
            ALTER COLUMN cost_usd DROP DEFAULT,
            ALTER COLUMN full_cost_usd DROP NOT NULL,
            ALTER COLUMN full_cost_usd DROP DEFAULT,
            ALTER COLUMN cache_savings_usd DROP NOT NULL,
            ALTER COLUMN cache_savings_usd DROP DEFAULT
        """
    )
    op.execute("CREATE INDEX model_usage_tenant_source_time ON audit.model_usage (tenant_id, key_source, created_at DESC)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS audit.model_usage_tenant_source_time")
    op.execute(
        """
        ALTER TABLE audit.model_usage
            DROP COLUMN billed_usd,
            DROP COLUMN key_source
        """
    )

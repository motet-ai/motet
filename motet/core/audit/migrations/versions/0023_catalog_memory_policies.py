"""
Motet - Platform migration 0023: memory policies

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Creates ``catalog.memory_policies``: one row per tenant holding its
    memory policy (the organization's memory and extraction switches, the
    extraction model and monthly budget, the sensitive categories memory
    may keep, summaries, and per-project and per-agent overrides). The
    memories API writes it and moves the ``memory_policy`` revision; the
    platform projects each row to ``{tenant}:policy:memory`` for seats.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as ``catalog.provider_policies`` (``catalog_rw``).
    - A tenant without a row runs the shipping default (extraction on for
      chat agents, Claude Haiku 5.5, no sensitive categories kept).
"""

from alembic import op

revision = "0023_catalog_memory_policies"
down_revision = "0022_command_events_detail"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.memory_policies (
            tenant_id  text        PRIMARY KEY,
            policy     jsonb       NOT NULL,
            updated_by text        NOT NULL DEFAULT '',
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.memory_policies TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.memory_policies")

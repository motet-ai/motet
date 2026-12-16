"""
Motet - Catalog migration: whether agents may use the model provider's own tools

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Adds ``catalog.provider_tool_settings``: for the organization, a
    project, an agent, or an agent in a project, whether a model request may
    carry the provider's own tools (its web search, run at the provider):
    ``denied`` or ``allowed``. Without a row they are denied. An additive
    change on the ``expand`` branch: the previous build neither reads nor
    writes it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The catalog login reads and writes it; the platform projects it with
      the action record's scopes and the check settings to
      ``{tenant}:policy:oversight``.
"""

from alembic import op

revision = "0036_provider_tool_settings"
down_revision = "0035_machine_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.provider_tool_settings (
            setting_id  text PRIMARY KEY,
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            mode        text NOT NULL CHECK (mode IN ('denied', 'allowed')),
            project_id  text NOT NULL DEFAULT '',
            agent_id    text NOT NULL DEFAULT '',
            created_by  text NOT NULL DEFAULT '',
            created_at  timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, project_id, agent_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.provider_tool_settings TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.provider_tool_settings")

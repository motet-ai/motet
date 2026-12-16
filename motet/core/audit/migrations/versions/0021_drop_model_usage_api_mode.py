"""
Motet - Platform migration 0021: model usage drops api_mode

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    ``audit.model_usage`` drops ``api_mode``. The ``adapter`` column records
    the protocol each call used (``responses``, ``chat_completions``,
    ``messages``), and nothing writes ``api_mode``.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Altering the partitioned parent alters every partition.
"""

from alembic import op

revision = "0021_drop_model_usage_api_mode"
down_revision = "0020_data_migrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit.model_usage DROP COLUMN IF EXISTS api_mode")


def downgrade() -> None:
    op.execute("ALTER TABLE audit.model_usage ADD COLUMN api_mode text")

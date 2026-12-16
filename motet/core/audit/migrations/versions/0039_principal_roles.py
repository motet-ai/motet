"""
Motet - Catalog migration: roles and kind in the principal directory

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-28

Description:
    ``catalog.principals`` gains ``roles`` (the roles the principal's last
    authentication carried, after scoping) and ``kind`` (``person``,
    ``service_account``, ``api_key`` or ``header``), so Manage's People
    lists an organization's people with their roles and leaves service
    accounts out. Rows written before this take ``person``, except
    service accounts and the API key, which their ids name. An additive
    change on the ``expand`` branch.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand
"""

from alembic import op

revision = "0039_principal_roles"
down_revision = "0037_device_command_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE catalog.principals ADD COLUMN IF NOT EXISTS roles text[] NOT NULL DEFAULT '{}'")
    op.execute("ALTER TABLE catalog.principals ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'person'")
    op.execute("UPDATE catalog.principals SET kind = 'service_account' WHERE principal_id LIKE 'service-account:%'")
    op.execute("UPDATE catalog.principals SET kind = 'api_key' WHERE principal_id = 'api_key'")


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.principals DROP COLUMN IF EXISTS kind")
    op.execute("ALTER TABLE catalog.principals DROP COLUMN IF EXISTS roles")

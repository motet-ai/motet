"""
Motet - Catalog migration: an approval's seen and notified marks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-25

Description:
    Adds ``catalog.approvals.seen_at`` (a client of the person's showed the
    request) and ``catalog.approvals.notified_at`` (their device was told,
    or there was no device to tell). ``imf.approvals.notify`` reads both
    from Postgres, so the notice never reads a tenant's Valkey and a
    sleeping tenant's request does not stop the pass. A partial index
    serves the notice's query. An additive change on the ``expand`` branch.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - Both columns are null until the mark is made.
"""

from alembic import op

revision = "0049_approval_notice_marks"
down_revision = "0048_tenant_services"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS seen_at timestamptz")
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS notified_at timestamptz")
    op.execute("CREATE INDEX IF NOT EXISTS approvals_awaiting_notice ON catalog.approvals (created_at) "
               "WHERE status = 'pending' AND seen_at IS NULL AND notified_at IS NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS catalog.approvals_awaiting_notice")
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS notified_at")
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS seen_at")

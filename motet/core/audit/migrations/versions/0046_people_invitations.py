"""
Motet - Platform migration 0046: the roles an invited person is to be given

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Adds ``catalog.people_invitations``: one row per organization and
    invited email, holding the roles the person is to be given once they
    have joined. The identity provider's invitation carries no roles, and a
    role cannot be given before the person is a member, so the People API
    writes the row when it sends the invitation and the platform workers'
    people sweep gives the roles and deletes it.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - On the ``expand`` branch: a new table nothing reads until the build
      that writes it runs.
    - ``catalog_rw`` (the API and the platform workers) reads, writes and
      deletes rows.
"""

from alembic import op

revision = "0046_people_invitations"
down_revision = "0045_seat_usage_package_peak"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.people_invitations (
            tenant_id   text        NOT NULL,
            email       text        NOT NULL,
            roles       text[]      NOT NULL DEFAULT '{}',
            invited_by  text        NOT NULL DEFAULT '',
            invited_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, email)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.people_invitations TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.people_invitations")

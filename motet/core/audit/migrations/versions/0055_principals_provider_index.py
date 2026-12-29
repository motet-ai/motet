"""
Motet - Catalog migration: an index for an identity provider's people

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Adds the partial index ``principals_provider_seen`` on
    ``catalog.principals``: tenant, provider, last seen (newest first) and
    principal id, for the rows a provider signed in. The list of one
    identity provider's people reads a page through it, so its cost does
    not grow with the number of people the provider has.

    An additive change on the ``expand`` branch: the previous build reads
    nothing of it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - Rows of the stack's own sign-in (``provider = ''``) are not in the
      index: ``PrincipalDirectory.people`` reads those by the primary key's
      tenant prefix.
    - Read by ``PrincipalDirectory.provider_people`` and
      ``provider_people_count`` (``motet.core.security.principal_directory``).
"""

from alembic import op

revision = "0055_principals_provider_index"
down_revision = "0054_principal_cutoffs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS principals_provider_seen ON catalog.principals "
        "(tenant_id, provider, last_seen_at DESC, principal_id DESC) WHERE provider <> ''"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS catalog.principals_provider_seen")

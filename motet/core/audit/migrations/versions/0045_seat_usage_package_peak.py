"""
Motet - Platform migration 0045: what each seat run's package used

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Adds to ``audit.seat_usage``:

    - ``package``: the package the run served (a bundle seat's or a skill
      workspace's bundle, an MCP server seat's service; '' for the rest),
      so seat time can be read per package;
    - ``peak_mib``: the run's peak memory as the guest reported it at
      quiesce (the bundle process cgroup's ``memory.peak``, else the
      largest process's ``VmHWM``);
    - ``oom_kills``: the out-of-memory kills the guest saw during the run;
    - ``quiesce_mib``: the guest's memory in use at quiesce.

    The last three are NULL for a run that ended without a quiesce (a
    discard, a lost run) and for every run before this migration. An index
    on (tenant_id, package, started_at) serves the per-package read.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - On the ``expand`` branch: nullable columns and a defaulted ``package``,
      which a build that does not write them leaves empty. The ingest role
      already has SELECT, INSERT and UPDATE on the table.
"""

from alembic import op

revision = "0045_seat_usage_package_peak"
down_revision = "0043_storage_sample_seat_bytes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit.seat_usage ADD COLUMN IF NOT EXISTS package text NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE audit.seat_usage ADD COLUMN IF NOT EXISTS peak_mib integer")
    op.execute("ALTER TABLE audit.seat_usage ADD COLUMN IF NOT EXISTS oom_kills integer")
    op.execute("ALTER TABLE audit.seat_usage ADD COLUMN IF NOT EXISTS quiesce_mib integer")
    op.execute(
        "CREATE INDEX IF NOT EXISTS seat_usage_tenant_package "
        "ON audit.seat_usage (tenant_id, package, started_at DESC) WHERE package <> ''"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS audit.seat_usage_tenant_package")
    for column in ("quiesce_mib", "oom_kills", "peak_mib", "package"):
        op.execute(f"ALTER TABLE audit.seat_usage DROP COLUMN IF EXISTS {column}")

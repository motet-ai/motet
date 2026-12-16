"""
Motet - Audit migrations: Alembic environment

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    The Alembic environment for the platform's Postgres schema, starting
    with the command audit record. Online migrations only: the runner
    (``motet.core.audit.migrate``) sets ``sqlalchemy.url`` on a
    programmatic Config; there is no alembic.ini. The version table is
    ``motet_alembic_version`` so it cannot collide with another tool's.

Dependencies:
    - alembic, sqlalchemy (psycopg driver)

Usage:
    python -m motet.core.audit.migrate   # runs this environment to head

Notes:
    - Migrations are raw SQL (``op.execute``): partitions, roles and
      row-level security have no ORM model.
"""

from alembic import context
from sqlalchemy import create_engine, pool

VERSION_TABLE = "motet_alembic_version"


def run_migrations_online() -> None:
    url = context.config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("audit migrations need sqlalchemy.url (set by motet.core.audit.migrate)")
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, version_table=VERSION_TABLE)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()

"""
Motet - Platform migrate: bring the platform Postgres schema to a phase's head

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    Runs the Alembic migrations in ``motet/core/audit/migrations`` against
    the platform database: the command audit record (schema ``audit``), the
    vault's rows (schema ``vault``) and the catalogs (schema ``catalog``),
    to the head of one deploy phase (``motet.core.deploy_phases``). A
    deploy runs ``--phase expand`` before the new platform starts and
    ``--phase contract`` after the seat roll; the bare form runs every
    phase, for a stack with no old seats (the local stack, tests). Alembic
    applies only what the version table does not record. The database is
    retried while it comes up. Then it provisions the least-privilege logins and seeds the
    tenants ``platform`` and ``operator``, each with its ``default`` project,
    in the catalog, so every stack has the tenants and projects the
    platform's principals, the staff and the API key work in.

Dependencies:
    - alembic, sqlalchemy with the psycopg driver
    - motet.core.tenancy.catalog_seed: the ``platform`` catalog rows
    - motet.core.deploy_phases: the phase names

Usage:
    python -m motet.core.audit.migrate                  # every phase; URL from the environment
    python -m motet.core.audit.migrate --phase expand   # a deploy, before the new platform starts
    python -m motet.core.audit.migrate --phase contract # after the seat roll
    python -m motet.core.audit.migrate --dsn postgresql://...

Notes:
    - Migrations after 0025 are on one of two branches. ``expand`` adds
      (the previous build ignores it) and runs before the new platform
      starts; ``contract`` removes what the previous build reads and runs
      once no seat runs that build. ``--phase all`` (the default, the local
      stack and tests) runs both.
    - The URL is ``--dsn``, else ``MOTET_AUDIT_MIGRATE_DSN``, else
      ``MOTET_POSTGRES_URL``: the migrator's own login (it owns the
      schema), not the ingest login.
    - ``postgresql://`` is rewritten to ``postgresql+psycopg://`` for
      SQLAlchemy.
    - After the migrations it provisions the least-privilege logins whose
      passwords are set (``MOTET_AUDIT_INGEST_DB_PASSWORD`` for
      ``motet_audit_ingester``, ``MOTET_AUDIT_API_DB_PASSWORD`` for
      ``motet_audit_api``, ``MOTET_AUDIT_RETENTION_DB_PASSWORD`` for
      ``motet_audit_retainer``, ``MOTET_VAULT_DB_PASSWORD`` for
      ``motet_vault_service``, ``MOTET_CATALOG_DB_PASSWORD`` for
      ``motet_catalog_service``); a password change takes effect on the next
      run.
    - The migrations change the schema and roles only; they read no other
      store.
    - The catalog seed writes rows only (``INSERT ... ON CONFLICT DO
      NOTHING``, with the migrator's own login): a run that finds them
      changes nothing. The platform worker's catalog reconcile projects a
      new tenant row to Valkey; the migrator sees no Valkey URL. The sample
      tenant ``acme`` is not seeded here.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Tuple

import structlog

from motet.core.deploy_phases import CHOICES, PHASE_ALL, PHASE_CONTRACT, PHASE_EXPAND, selected

logger = structlog.get_logger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def migrate_dsn(explicit: Optional[str] = None) -> str:
    for candidate in (explicit, os.environ.get("MOTET_AUDIT_MIGRATE_DSN"), os.environ.get("MOTET_POSTGRES_URL")):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def sqlalchemy_url(dsn: str) -> str:
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if dsn.startswith(prefix):
            return "postgresql+psycopg://" + dsn[len(prefix):]
    raise ValueError("the audit migration needs a postgresql:// URL")


def alembic_config(dsn: str):
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # Alembic's config is ConfigParser-backed: a literal % must be doubled.
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url(dsn).replace("%", "%%"))
    return cfg


# What each phase brings the schema to: a branch's head, or every head.
PHASE_TARGETS = {PHASE_EXPAND: "expand@head", PHASE_CONTRACT: "contract@head", PHASE_ALL: "heads"}


def upgrade(dsn: str, *, phase: str = PHASE_ALL, retries: int = 6, retry_delay: float = 10.0) -> None:
    from alembic import command

    phase = selected(phase) or PHASE_ALL
    cfg = alembic_config(dsn)
    for attempt in range(1, retries + 1):
        try:
            command.upgrade(cfg, PHASE_TARGETS[phase])
            logger.info("audit_migrations_at_head", phase=phase)
            return
        except Exception as exc:
            if attempt == retries or "could not connect" not in str(exc).lower() and "connection" not in str(exc).lower():
                raise
            logger.warning("audit_migrate_retry", attempt=attempt, error=str(exc)[:200])
            time.sleep(retry_delay)


# Least-privilege logins: (login, password env var, group roles, inherit).
# The API login is NOINHERIT: it can read nothing until a request sets
# motet_audit_reader (one tenant, by motet.tenant_id) or motet_audit_admin.
LOGINS = (
    ("motet_audit_ingester", "MOTET_AUDIT_INGEST_DB_PASSWORD", ("motet_audit_ingest",), True),
    ("motet_audit_api", "MOTET_AUDIT_API_DB_PASSWORD", ("motet_audit_reader", "motet_audit_admin"), False),
    ("motet_audit_retainer", "MOTET_AUDIT_RETENTION_DB_PASSWORD", ("motet_audit_retention",), True),
    # The vault's rows: the API, the platform worker and vault-init.
    ("motet_vault_service", "MOTET_VAULT_DB_PASSWORD", ("motet_vault_rw",), True),
    # The catalogs (service accounts, tenants, bundle registries): the API,
    # the platform worker and vault-init.
    ("motet_catalog_service", "MOTET_CATALOG_DB_PASSWORD", ("catalog_rw",), True),
)


def provision_logins(dsn: str) -> list:
    """Create or update each login whose password is in the environment; the logins provisioned."""
    import psycopg
    from psycopg import sql

    done = []
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        for login, env_var, groups, inherit in LOGINS:
            password = (os.environ.get(env_var) or "").strip()
            if not password:
                continue
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (login,))
            verb = "ALTER" if cur.fetchone() else "CREATE"
            cur.execute(sql.SQL("{} ROLE {} WITH LOGIN {} PASSWORD {}").format(
                sql.SQL(verb), sql.Identifier(login), sql.SQL("INHERIT" if inherit else "NOINHERIT"),
                sql.Literal(password),
            ))
            for group in groups:
                cur.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), sql.Identifier(login)))
            done.append(login)
    if done:
        logger.info("audit_logins_provisioned", logins=done)
    return done


@contextmanager
def _catalog_record(dsn: str) -> Iterator[Any]:
    """The tenant catalog record over ``dsn`` (the migrator's login), closed after use."""
    from motet.core.records.postgres import PostgresPool
    from motet.core.tenancy.tenant_catalog_record import PostgresTenantCatalogRecord

    pool = PostgresPool(dsn, name="migrator_catalog", max_idle=1)
    try:
        yield PostgresTenantCatalogRecord(pool)
    finally:
        pool.close()


def seed_catalog(dsn: str) -> Tuple[bool, bool]:
    """The ``platform`` and ``operator`` tenants and their ``default`` projects, when missing; (any tenant created, any project created)."""
    from motet.core.tenancy.catalog_seed import STACK_SEEDS, seed_tenant

    tenant_created = project_created = False
    with _catalog_record(dsn) as record:
        for seed in STACK_SEEDS:
            tenant, project = seed_tenant(record, seed)
            tenant_created, project_created = tenant_created or tenant, project_created or project
            logger.info("catalog_tenant_seeded", tenant_id=seed.id, tenant_created=tenant, project_created=project)
    return tenant_created, project_created


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Bring the platform Postgres schema (audit, vault, catalog) to head")
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--phase", choices=CHOICES, default=PHASE_ALL,
                        help="expand (a deploy), contract (after the seat roll) or all (default)")
    args = parser.parse_args(argv)
    dsn = migrate_dsn(args.dsn)
    if not dsn:
        print("audit migrate: no database URL (MOTET_AUDIT_MIGRATE_DSN / MOTET_POSTGRES_URL); nothing to do")
        return 0
    upgrade(dsn, phase=args.phase)
    print(f"audit migrate: at head ({args.phase})")
    logins = provision_logins(dsn)
    print("audit migrate: logins " + (", ".join(logins) if logins else "none (no passwords set)"))
    tenant_created, project_created = seed_catalog(dsn)
    print("audit migrate: catalog platform and operator "
          + ("created" if tenant_created or project_created else "present"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

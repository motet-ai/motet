"""
Motet - Catalog seed unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    Pins the catalog seed every stack starts with: the migrator
    (``python -m motet.core.audit.migrate``) writes the ``platform`` and
    ``operator`` tenants and their ``default`` projects after the
    migrations, a second run changes nothing, the sample ``acme`` tenant is
    never written by it, and an API-key request (an ``operator``
    principal) placed in a project is served on a catalog that held nothing
    before the migrator ran. ``TenantRegistry.ensure_defaults``
    writes through the same seed and adds ``acme``. The local stack's
    migrator runs this checkout's code (the checkout is mounted), so a
    source-only change to the migrations or the seed reaches ``local up``.

Dependencies:
    - pytest; fastapi TestClient around ``get_current_principal``
    - tests.fixtures.memory_catalog: the per-test catalog (``memory_records``)
    - tests.fixtures.memory_redis: Valkey for ``TenantRegistry``

Usage:
    pytest tests/unit/core/test_catalog_seed.py -q

Notes:
    - ``migrate.main`` runs with the Alembic upgrade and the login
      provisioning stubbed and the catalog record swapped for the in-memory
      one; everything after them is the real startup path.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motet.core.audit import migrate
from motet.core.tenancy import tenant_registry as tr
from motet.core.tenancy.catalog_seed import DEFAULT_PROJECT_ID, OPERATOR_SEED, PLATFORM_SEED, SAMPLE_SEED
from motet.core.tenancy.tenant_registry import TenantRegistry
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.shared.errors import register_error_handlers
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def catalog(memory_records: Dict[str, Any]) -> Any:
    """An empty catalog, as on a fresh or wiped stack."""
    record = memory_records["tenant"]
    assert record.list_tenants() == []
    return record


@pytest.fixture
def run_migrator(catalog: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``migrate.main`` against ``catalog``; the steps it ran, in order."""
    steps: List[str] = []
    monkeypatch.setattr(migrate, "upgrade", lambda dsn, phase="all": steps.append("upgrade"))
    monkeypatch.setattr(migrate, "provision_logins", lambda dsn: steps.append("logins") or [])

    @contextmanager
    def _record(dsn: str) -> Iterator[Any]:
        assert dsn == "postgresql://owner@db/motet"
        steps.append("seed")
        yield catalog

    monkeypatch.setattr(migrate, "_catalog_record", _record)

    def _run() -> List[str]:
        steps.clear()
        assert migrate.main(["--dsn", "postgresql://owner@db/motet"]) == 0
        return list(steps)

    return _run


@pytest.fixture
def api_key_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_API_KEY", "secret")
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", "")
    monkeypatch.delenv("MOTET_PROJECT_ID", raising=False)


def _in_a_project() -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/whoami")
    async def whoami(principal: Principal = Depends(get_current_principal)) -> Dict[str, Any]:
        return {"tenant_id": principal.tenant_id, "project_id": principal.project_id}

    return TestClient(app)


def test_the_migrator_seeds_platform_operator_and_their_default_projects_after_the_migrations(
    catalog: Any, run_migrator: Any,
) -> None:
    assert run_migrator() == ["upgrade", "logins", "seed"]
    for seed, name in ((PLATFORM_SEED, "Motet Platform"), (OPERATOR_SEED, "Motet Operator")):
        tenant = catalog.get_tenant(seed.id)
        assert tenant is not None
        assert (tenant["name"], tenant["status"]) == (name, "active")
        project = catalog.get_project(seed.id, DEFAULT_PROJECT_ID)
        assert project is not None and project["status"] == "active"


def test_a_second_migrator_run_changes_nothing(catalog: Any, run_migrator: Any) -> None:
    run_migrator()
    tenants, projects, revisions = catalog.list_tenants(), catalog.list_projects("platform"), catalog.revisions()
    run_migrator()
    assert catalog.list_tenants() == tenants
    assert catalog.list_projects("platform") == projects
    assert catalog.revisions() == revisions


def test_the_migrator_never_seeds_the_sample_tenant(catalog: Any, run_migrator: Any) -> None:
    run_migrator()
    assert sorted(row["id"] for row in catalog.list_tenants()) == ["operator", "platform"]
    assert catalog.get_tenant(SAMPLE_SEED.id) is None


def test_the_migrator_restores_a_missing_default_project_and_keeps_the_tenant_row(
    catalog: Any, run_migrator: Any,
) -> None:
    catalog.tenants["platform"] = {"id": "platform", "name": "Ops", "status": "active", "description": "",
                                   "created_at": "2026-01-01T00:00:00+00:00",
                                   "updated_at": "2026-01-01T00:00:00+00:00"}
    run_migrator()
    assert catalog.get_tenant("platform")["name"] == "Ops"
    assert catalog.get_project("platform", DEFAULT_PROJECT_ID) is not None


def test_an_api_key_request_in_a_project_is_served_once_the_migrator_ran(
    api_key_only: None, catalog: Any, run_migrator: Any,
) -> None:
    from motet.interfaces.api.shared.projects import forget_project_status

    client = _in_a_project()
    refused = client.get("/whoami", headers={"X-API-Key": "secret"})
    assert (refused.status_code, refused.json()["code"]) == (404, "project_not_found")

    run_migrator()
    forget_project_status("operator", DEFAULT_PROJECT_ID)
    served = client.get("/whoami", headers={"X-API-Key": "secret"})
    assert served.status_code == 200, served.text
    assert served.json() == {"tenant_id": "operator", "project_id": "default"}


def test_ensure_defaults_adds_only_the_sample_tenant_after_the_migrator(
    catalog: Any, run_migrator: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = MemoryRedis()
    monkeypatch.setattr(tr, "get_sync_redis_client", lambda _cid: fake)
    run_migrator()

    created = TenantRegistry().ensure_defaults()
    assert created == {"tenants": 1, "projects": 1}
    assert sorted(row["id"] for row in catalog.list_tenants()) == ["acme", "operator", "platform"]
    assert catalog.get_tenant("acme")["name"] == SAMPLE_SEED.name
    assert TenantRegistry().ensure_defaults() == {"tenants": 0, "projects": 0}


def test_the_local_migrator_runs_this_checkouts_migrations_and_seed() -> None:
    """A pre-release ``local up`` reuses built images until their dependencies change; the seed must not wait for that."""
    import yaml

    compose = yaml.safe_load((Path(__file__).resolve().parents[3] / "docker-compose.distributed.yml").read_text())
    migrator = compose["services"]["migrator"]
    assert migrator["command"] == ["python", "-m", "motet.core.audit.migrate"]
    assert ".:/app" in migrator.get("volumes", [])
    assert compose["services"]["vault-init"]["depends_on"]["migrator"] == {
        "condition": "service_completed_successfully"}

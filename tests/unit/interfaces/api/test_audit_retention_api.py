"""
Motet - Organization audit retention tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An organization's admin sets how long its audit rows are kept
    (``PUT /api/v1/tenants/{id}/audit-retention``): between 30 days and
    the operator's maximum, or 0 for the platform's default. The setting is
    kept when the operator provisions the domain again without naming it,
    and replaced when the operator names it. The Audit row is written
    first; when it cannot be, nothing changes (503). A member and another
    organization's admin are refused.

Dependencies:
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry over an in-memory Valkey
    - motet.interfaces.http.app: the route, with the principal overridden

Usage:
    pytest tests/unit/interfaces/api/test_audit_retention_api.py -q

Notes:
    - ``record_api_action`` is replaced by a list; ``"fail"`` on it makes the next row fail.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.tenancy.tenant_domains import (
    TenantDomainRegistry,
    TenantDomainValidationError,
    effective_audit_retention_days,
)
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    monkeypatch.delenv("MOTET_AUDIT_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("MOTET_AUDIT_RETENTION_MAX_DAYS", raising=False)
    reg = TenantDomainRegistry(redis_client=MemoryRedis())
    reg.upsert_domain(tenant_id="acme")
    return reg


@pytest.fixture()
def audit(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    rows: List[Any] = []

    def _record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        if rows and rows[-1] == "fail":
            rows.pop()
            raise ConnectionError("Valkey down")
        rows.append({**envelope, "strict": strict})

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
    return rows


@pytest.fixture()
def client(registry: TenantDomainRegistry, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    monkeypatch.setattr(tenants, "_domain_registry", lambda: registry)
    yield TestClient(app)
    from motet.interfaces.api.shared.auth import get_authenticated_principal

    app.dependency_overrides.pop(get_authenticated_principal, None)


def _as(principal: Principal) -> None:
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.http import app

    app.dependency_overrides[get_authenticated_principal] = lambda: principal


def test_the_setting_stays_within_the_platforms_bounds(registry: TenantDomainRegistry,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    assert effective_audit_retention_days(registry.get_domain("acme")) == 365
    assert registry.set_audit_retention("acme", 30).audit_retention_days == 30
    assert registry.set_audit_retention("acme", 730).audit_retention_days == 730
    for days in (29, 731, -1):
        with pytest.raises(TenantDomainValidationError, match="between 30 and 730 days"):
            registry.set_audit_retention("acme", days)
    assert effective_audit_retention_days(registry.get_domain("acme")) == 730
    assert registry.set_audit_retention("acme", 0).audit_retention_days == 0
    assert effective_audit_retention_days(registry.get_domain("acme")) == 365
    monkeypatch.setenv("MOTET_AUDIT_RETENTION_MAX_DAYS", "400")
    with pytest.raises(TenantDomainValidationError, match="between 30 and 400 days"):
        registry.set_audit_retention("acme", 401)
    with pytest.raises(TenantDomainValidationError, match="has no compute domain"):
        registry.set_audit_retention("globex", 90)


def test_a_provision_that_does_not_name_it_keeps_the_admins_setting(registry: TenantDomainRegistry) -> None:
    registry.set_audit_retention("acme", 90)
    assert registry.upsert_domain(tenant_id="acme", tier="pro").audit_retention_days == 90
    assert registry.upsert_domain(tenant_id="acme", audit_retention_days=None).audit_retention_days == 90
    assert registry.upsert_domain(tenant_id="acme", audit_retention_days=200).audit_retention_days == 200


def test_the_provision_command_leaves_it_out_unless_named() -> None:
    from motet.core.commands.command_data_classes import ProvisionTenantData

    assert ProvisionTenantData(tenant_id="acme").audit_retention_days is None
    assert ProvisionTenantData(tenant_id="acme", audit_retention_days=0).audit_retention_days == 0


def test_the_organizations_admin_sets_it_and_the_audit_row_comes_first(
        client: TestClient, registry: TenantDomainRegistry, audit: List[Any]) -> None:
    _as(Principal(id="ada", roles=["tenant-admin"], tenant_id="acme"))
    set_ = client.put("/api/v1/tenants/acme/audit-retention", json={"days": 180})
    assert set_.status_code == 200, set_.text
    assert set_.json()["audit_retention_days"] == 180
    (row,) = audit
    assert (row["command_type"], row["tenant_id"], row["principal_id"], row["strict"]) == (
        "api.audit_retention_set", "acme", "ada", True)
    assert row["detail"] == "platform default -> 180 days"
    back = client.put("/api/v1/tenants/acme/audit-retention", json={"days": 0})
    assert back.status_code == 200 and back.json()["audit_retention_days"] == 0
    assert audit[-1]["detail"] == "180 -> platform default days"


def test_outside_the_bounds_or_unrecorded_changes_nothing(
        client: TestClient, registry: TenantDomainRegistry, audit: List[Any]) -> None:
    _as(Principal(id="ada", roles=["tenant-admin"], tenant_id="acme"))
    registry.set_audit_retention("acme", 90)
    for days in (29, 731):
        assert client.put("/api/v1/tenants/acme/audit-retention", json={"days": days}).status_code == 400
    assert client.put("/api/v1/tenants/acme/audit-retention", json={"days": -1}).status_code == 422
    audit.append("fail")
    refused = client.put("/api/v1/tenants/acme/audit-retention", json={"days": 400})
    assert refused.status_code == 503
    assert audit == [] and registry.get_domain("acme").audit_retention_days == 90


def test_a_member_and_another_organizations_admin_are_refused(
        client: TestClient, registry: TenantDomainRegistry, audit: List[Any]) -> None:
    _as(Principal(id="bo", roles=["user"], tenant_id="acme"))
    assert client.put("/api/v1/tenants/acme/audit-retention", json={"days": 90}).status_code == 403
    _as(Principal(id="gus", roles=["tenant-admin"], tenant_id="globex"))
    assert client.put("/api/v1/tenants/acme/audit-retention", json={"days": 90}).status_code == 403
    assert audit == [] and registry.get_domain("acme").audit_retention_days == 0

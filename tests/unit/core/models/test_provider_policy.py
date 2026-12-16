"""
Motet - Provider Policy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    The provider policy: the effective policy from the platform default
    and a tenant's override (per provider fallback, the tenant's own
    tightening, allowance and markup inherited field by field); its
    projection per tenant (a default change moves every tenant's); billing
    under it (allowance credit, refuse / warn / bill_overage, markup); the
    resolver refusing the platform's key once a ``refuse`` allowance is
    used up; and the policy API's rules (a tenant's admin only tightens).

Dependencies:
    - motet.core.models.provider_policy, motet.core.cost.billing, motet.core.models.provider_keys
    - motet.interfaces.api.v1.providers and tenants on a FastAPI TestClient
    - tests.fixtures.memory_redis.MemoryRedis; the memory provider policy record (unit conftest)

Usage:
    pytest tests/unit/core/models/test_provider_policy.py -q

Notes:
    - ``provider_policy._redis`` is pinned to one MemoryRedis per test.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.models import provider_policy as pp
from motet.core.models.provider_policy import Allowance, PolicyDocument, ProviderTerms, effective
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis

PLATFORM_ADMIN = Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])
ACME_ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    from tests.fixtures.memory_redis import pin_redis_manager

    store = MemoryRedis()
    pin_redis_manager(monkeypatch, store)
    monkeypatch.setattr(pp, "_redis", lambda: store)
    monkeypatch.setattr(pp, "_catalog_tenants", lambda: ["acme", "globex"])
    return store


@pytest.fixture
def record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["provider_policy"]


# --- the effective policy -------------------------------------------------------


def test_the_shipping_default_allows_every_provider_with_no_allowance_or_markup() -> None:
    policy = effective(None, None)
    assert all(policy.fallback.values()) and policy.allowance is None and policy.markup_pct == 0.0


def test_a_tenants_override_wins_per_provider_and_its_tightening_applies_last() -> None:
    default = PolicyDocument(default=ProviderTerms(platform_fallback=False),
                             providers={"anthropic": ProviderTerms(platform_fallback=True)},
                             allowance=Allowance(usd=25, period="once", on_exhausted="refuse"), markup_pct=10)
    tenant = PolicyDocument(providers={"openai": ProviderTerms(platform_fallback=True)},
                            own_keys_only=["anthropic"])
    policy = effective(default, tenant)
    assert policy.fallback["openai"] is True            # the tenant's override
    assert policy.fallback["anthropic"] is False         # the default allows it, the tenant tightened it
    assert policy.platform_fallback["anthropic"] is True
    assert policy.fallback["xai"] is False               # the default's "every provider not listed"
    assert policy.allowance.usd == 25 and policy.markup_pct == 10.0  # inherited


# --- the projection --------------------------------------------------------------


def test_a_write_projects_the_tenants_effective_policy(redis, record) -> None:
    pp.write_policy("acme", PolicyDocument(providers={"openai": ProviderTerms(platform_fallback=False)}),
                    actor="motet-admin", redis=redis, record=record)
    assert pp.effective_policy("acme").allows("openai") is False
    assert pp.effective_policy("acme").allows("anthropic") is True


def test_a_default_change_moves_every_tenants_projection(redis, record) -> None:
    pp.write_policy("acme", PolicyDocument(own_keys_only=["xai"]), actor="acme-admin", redis=redis, record=record)
    pp.write_policy("platform", PolicyDocument(default=ProviderTerms(platform_fallback=False)),
                    actor="motet-admin", redis=redis, record=record)
    assert pp.effective_policy("globex").allows("openai") is False   # a tenant with no row of its own
    acme = pp.effective_policy("acme")
    assert acme.allows("openai") is False and acme.own_keys_only == ["xai"]


def test_a_lost_projection_is_rebuilt(redis, record) -> None:
    pp.write_policy("platform", PolicyDocument(markup_pct=5), actor="motet-admin", redis=redis, record=record)
    redis._data.clear()  # Valkey lost everything
    report = pp.reconcile_policy_projection(redis, record)
    assert set(report["rebuilt"]) == {"acme", "globex"}
    assert pp.effective_policy("acme").markup_pct == 5.0


class _BrokenRecord:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def get(self, owner: str) -> Any:
        raise self.exc


def test_a_process_with_no_catalog_login_and_no_projection_reads_the_shipping_default(redis, monkeypatch) -> None:
    from motet.core.records.catalog import CatalogUnavailable

    monkeypatch.setattr(pp, "get_provider_policy_record", lambda: _BrokenRecord(CatalogUnavailable("no login")))
    assert pp.effective_policy("acme") == effective(None, None)


def test_a_record_read_error_refuses_instead_of_the_shipping_default(redis, monkeypatch) -> None:
    """An outage never drops a tenant's own-keys-only or provider denials (fails closed)."""
    monkeypatch.setattr(pp, "get_provider_policy_record", lambda: _BrokenRecord(ConnectionError("postgres down")))
    with pytest.raises(pp.ProviderPolicyUnavailable):
        pp.effective_policy("acme")
    with pytest.raises(pp.ProviderPolicyUnavailable):
        pp.platform_fallback_allowed("acme", "openai")


def test_clearing_keeps_the_tenants_own_tightening(redis, record) -> None:
    pp.write_policy("acme", PolicyDocument(markup_pct=50, own_keys_only=["openai"]), actor="x", redis=redis,
                    record=record)
    pp.clear_policy("acme", actor="motet-admin", redis=redis, record=record)
    assert record.get("acme") == PolicyDocument(own_keys_only=["openai"])
    assert pp.effective_policy("acme").markup_pct == 0.0


# --- billing -----------------------------------------------------------------------


def _bill(cost: float, source: str = "platform") -> Any:
    from motet.core.cost.billing import billed_usd

    return billed_usd(tenant_id="acme", provider="openai", key_source=source, cost_usd=cost)


def test_markup_without_an_allowance(redis, record) -> None:
    pp.write_policy("acme", PolicyDocument(markup_pct=20), actor="x", redis=redis, record=record)
    assert _bill(1.0) == pytest.approx(1.2)
    assert _bill(1.0, "tenant") == 0.0


@pytest.mark.parametrize("on_exhausted, past", [("bill_overage", 0.5 * 1.1), ("warn", 0.0), ("refuse", 0.5 * 1.1)])
def test_an_allowance_is_credit_then_its_action(redis, record, monkeypatch, on_exhausted, past) -> None:
    events: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.global_bus",
                        type("Bus", (), {"publish": staticmethod(lambda e: events.append(e))})())
    pp.write_policy("acme", PolicyDocument(allowance=Allowance(usd=1.0, period="month", on_exhausted=on_exhausted),
                                           markup_pct=10), actor="x", redis=redis, record=record)
    assert _bill(0.5) == 0.0                     # inside the allowance
    assert _bill(1.0) == pytest.approx(past)     # 0.5 covered, 0.5 past it
    assert pp.allowance_used("acme", pp.effective_policy("acme").allowance) == pytest.approx(1.5)
    assert [e["kind"] for e in events] == (["providers.allowance_exhausted"] * 2 if on_exhausted == "warn" else [])


def test_a_used_up_refuse_allowance_refuses_the_platform_key(redis, record) -> None:
    from motet.core.models.provider_keys import ProviderKeyRefused, resolve_provider_key

    class _NoRows:
        def read_as_runtime(self, key: str, *, tenant_id: Any, project_id: Any = None) -> Any:
            return None, ""

    cfg = type("Cfg", (), {"openai_api_key": "sk-platform"})()
    pp.write_policy("acme", PolicyDocument(allowance=Allowance(usd=1.0, on_exhausted="refuse")), actor="x",
                    redis=redis, record=record)
    assert resolve_provider_key(tenant_id="acme", provider="openai", vault_client=_NoRows(), cfg=cfg).api_key
    pp.add_platform_spend("acme", pp.effective_policy("acme").allowance, 1.0, redis=redis)
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="openai", vault_client=_NoRows(), cfg=cfg)
    assert refused.value.reason == "allowance_exhausted"


# --- the policy API ----------------------------------------------------------------


def _client(principal: Principal) -> TestClient:
    import motet.interfaces.api.v1.providers as providers_api
    import motet.interfaces.api.v1.tenants as tenants_api
    from motet.interfaces.api.shared.auth import get_authenticated_principal

    app = FastAPI()
    app.include_router(providers_api.router)
    app.include_router(tenants_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def test_platform_admins_set_the_default_and_an_override(redis, record, audits) -> None:
    admin = _client(PLATFORM_ADMIN)
    answer = admin.put("/api/v1/providers/policy", json={"default": {"platform_fallback": True},
                                                         "allowance": {"usd": 25, "period": "once"}})
    assert answer.status_code == 200 and answer.json()["default"]["allowance"]["usd"] == 25
    answer = admin.put("/api/v1/tenants/acme/provider-policy",
                       json={"providers": {"openai": {"platform_fallback": False}}, "markup_pct": 15})
    assert answer.status_code == 200
    body = answer.json()
    assert body["effective"]["fallback"]["openai"] is False and body["effective"]["markup_pct"] == 15
    assert body["effective"]["allowance"]["usd"] == 25          # inherited
    assert [a["command_type"] for a in audits] == ["api.provider_policy_set", "api.provider_policy_set"]
    assert admin.delete("/api/v1/tenants/acme/provider-policy").json()["override"] is None


def test_a_tenants_admin_may_only_tighten(redis, record, audits) -> None:
    tenant = _client(ACME_ADMIN)
    assert tenant.put("/api/v1/tenants/acme/provider-policy", json={"markup_pct": 0}).status_code == 403
    assert tenant.put("/api/v1/providers/policy", json={"markup_pct": 0}).status_code == 403
    assert tenant.put("/api/v1/tenants/globex/provider-policy", json={"own_keys_only": ["openai"]}).status_code == 403
    answer = tenant.put("/api/v1/tenants/acme/provider-policy", json={"own_keys_only": ["openai"]})
    assert answer.status_code == 200 and answer.json()["effective"]["fallback"]["openai"] is False
    assert tenant.put("/api/v1/tenants/acme/provider-policy", json={"own_keys_only": []}).json()[
        "effective"]["fallback"]["openai"] is True              # it may undo its own tightening
    assert tenant.delete("/api/v1/tenants/acme/provider-policy").status_code == 403
    assert tenant.put("/api/v1/tenants/acme/provider-policy", json={"own_keys_only": ["acme-ai"]}).status_code == 400


def test_the_providers_listing_says_whether_the_policy_is_editable(redis, record, monkeypatch) -> None:
    import motet.interfaces.api.v1.vault as vault_api
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    pp.write_policy("acme", PolicyDocument(own_keys_only=["openai"],
                                           allowance=Allowance(usd=5, period="month")), actor="x", redis=redis,
                    record=record)
    body = _client(ACME_ADMIN).get("/api/v1/providers").json()
    openai = next(p for p in body["providers"] if p["provider"] == "openai")
    assert openai["own_key_only"] is True and openai["platform_fallback"] is False and openai["platform_allowed"]
    assert body["policy_editable"] is False and body["allowance"]["usd"] == 5
    assert _client(PLATFORM_ADMIN).get("/api/v1/providers", params={"tenant_id": "acme"}).json()["policy_editable"]


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope: rows.append(dict(envelope)))
    return rows

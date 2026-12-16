"""
Motet - Providers API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    ``/api/v1/providers``: an admin sets, tests and removes the
    organization's provider keys; a key is stored only after the provider
    accepts it, and is never returned; a key with its own endpoint is
    checked on the organization's seat from a staged row the check removes
    again, and a private or plain-http endpoint is refused before any call;
    a tenant's admin manages only its own tenant; each change is an audit
    row without the key. The validation call itself is checked against a
    fake HTTP answer.

Dependencies:
    - motet.interfaces.api.v1.providers on a FastAPI app with TestClient
    - tests.fixtures.memory_vault: a real vault service on MemoryRedis
    - motet.core.models.provider_key_check: the validation call

Usage:
    pytest tests/unit/interfaces/api/test_providers_api.py -q

Notes:
    - ``check_provider_key`` is patched where the store calls it, so no
      test reaches a provider.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.providers as providers_api
import motet.interfaces.api.v1.vault as vault_api
from motet.core.models import provider_key_store as store
from motet.core.models.provider_key_check import KeyCheck, check_provider_key, unpriced_models
from motet.core.models.provider_keys import ProviderKeyDocument
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal

pytestmark = pytest.mark.unit

ACME_ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])
ACME_USER = Principal(id="acme-user", tenant_id="acme", roles=["user"])
PLATFORM_ADMIN = Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])

SECRET = "sk-acme-very-secret-9z9z"


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    # The platform's own keys: none in this process's configuration.
    for name in ("OPENAI", "ANTHROPIC", "XAI", "GEMINI", "MOONSHOT", "DEEPSEEK", "META"):
        monkeypatch.delenv(f"MOTET_{name}_API_KEY", raising=False)
    # Nor in a checkout's .env, which Config reads from the working directory.
    from motet.core.config import Config

    monkeypatch.setitem(Config.model_config, "env_file", None)
    return service


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Every validation call the store makes, answered ok unless the key ends in ``bad``."""
    calls: List[Dict[str, Any]] = []

    def _check(provider: str, doc: ProviderKeyDocument, **kw: Any) -> KeyCheck:
        calls.append({"provider": provider, "last_four": doc.last_four})
        if doc.api_key.endswith("bad"):
            return KeyCheck(False, "OpenAI rejected the key (HTTP 401)", 401)
        return KeyCheck(True, "OpenAI accepted the key", 200, ("gpt-5",))

    monkeypatch.setattr(store, "check_provider_key", _check)
    return calls


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope: rows.append(dict(envelope)))
    return rows


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(providers_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def _row(body: Dict[str, Any], provider: str) -> Dict[str, Any]:
    return next(p for p in body["providers"] if p["provider"] == provider)


def test_a_key_is_stored_after_the_provider_accepts_it_and_never_returned(vault, checks, audits) -> None:
    client = _client(ACME_ADMIN)
    answer = client.put("/api/v1/providers/openai/key", json={"api_key": SECRET, "organization": "org-1"})
    assert answer.status_code == 200 and answer.json()["ok"] is True
    assert answer.json()["status"]["key_source"] == "tenant"

    listing = client.get("/api/v1/providers")
    assert listing.status_code == 200 and SECRET not in listing.text
    openai = _row(listing.json(), "openai")
    assert openai["own_key"]["last_four"] == "9z9z" and openai["own_key"]["organization"] == "org-1"
    assert openai["own_key"]["set_by"] == "acme-admin" and openai["own_key"]["tested_at"]
    assert _row(listing.json(), "anthropic")["key_source"] is None  # no key of its own and none on the platform

    assert vault.read_tenant_row("acme", "provider:openai")[1]["api_key"] == SECRET
    assert [(a["command_type"], a["task_id"], a["principal_id"]) for a in audits] == [
        ("api.provider_key_set", "provider:openai:…9z9z", "acme-admin")]
    assert all(SECRET not in json.dumps(a, default=str) for a in audits)


def test_a_key_the_provider_refuses_is_not_stored(vault, checks, audits) -> None:
    answer = _client(ACME_ADMIN).put("/api/v1/providers/openai/key", json={"api_key": "sk-acme-bad"})
    assert answer.status_code == 200 and answer.json()["ok"] is False and "401" in answer.json()["message"]
    assert vault.read_tenant_row("acme", "provider:openai") is None
    assert [a["command_type"] for a in audits] == ["api.provider_key_set_failed"]


def test_a_key_with_its_own_endpoint_is_checked_on_the_seat_from_a_staged_row(vault, checks, monkeypatch) -> None:
    seen: List[Any] = []

    def _seat(tenant_id: str, provider: str) -> KeyCheck:
        staged = vault.read_tenant_row(tenant_id, "provider:openai:pending")
        seen.append((tenant_id, provider, staged[1]["base_url"] if staged else None))
        return KeyCheck(True, "accepted", 200, ("my-llama", "gpt-4o-mini"))

    monkeypatch.setattr(providers_api, "_seat_check", _seat)
    monkeypatch.setattr(store, "endpoint_problem", lambda provider, doc: None)
    answer = _client(ACME_ADMIN).put("/api/v1/providers/openai/key", json={
        "api_key": SECRET, "base_url": "https://gw.example.com/v1",
        "models": {"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}})
    assert answer.json()["ok"] is True
    assert seen == [("acme", "openai", "https://gw.example.com/v1")]
    assert checks == []  # never called from the API
    assert vault.read_tenant_row("acme", "provider:openai:pending") is None
    stored = vault.read_tenant_row("acme", "provider:openai")[1]
    assert stored["base_url"] == "https://gw.example.com/v1" and stored["unpriced_models"] == []


@pytest.mark.parametrize("body, why", [
    ({"api_key": SECRET, "base_url": "http://gw.example.com/v1"}, "https"),
    ({"api_key": SECRET, "base_url": "https://10.0.0.5/v1"}, "non-public"),
])
def test_a_refused_endpoint_is_never_called(vault, checks, monkeypatch, body, why) -> None:
    monkeypatch.setattr(providers_api, "_seat_check", lambda *a: pytest.fail("no check for a refused endpoint"))
    answer = _client(ACME_ADMIN).put("/api/v1/providers/openai/key", json=body)
    assert answer.status_code == 400 and why in answer.json()["detail"]
    assert checks == [] and vault.read_tenant_row("acme", "provider:openai") is None


def test_gemini_keys_carry_no_endpoint(vault, checks) -> None:
    answer = _client(ACME_ADMIN).put("/api/v1/providers/gemini/key",
                                     json={"api_key": SECRET, "base_url": "https://gw.example.com/v1"})
    assert answer.status_code == 400 and "cannot carry their own endpoint" in answer.json()["detail"]


def test_test_and_remove(vault, checks, audits) -> None:
    client = _client(ACME_ADMIN)
    client.put("/api/v1/providers/openai/key", json={"api_key": SECRET})
    assert client.post("/api/v1/providers/openai/test").json()["ok"] is True
    removed = client.delete("/api/v1/providers/openai/key")
    assert removed.status_code == 200 and removed.json()["own_key"] is None
    assert vault.read_tenant_row("acme", "provider:openai") is None
    assert [a["command_type"] for a in audits] == [
        "api.provider_key_set", "api.provider_key_tested", "api.provider_key_removed"]
    assert client.post("/api/v1/providers/openai/test").json()["ok"] is False


def test_who_may_manage_keys(vault, checks) -> None:
    assert _client(ACME_USER).get("/api/v1/providers").status_code == 403
    assert _client(ACME_ADMIN).get("/api/v1/providers", params={"tenant_id": "globex"}).status_code == 403
    assert _client(PLATFORM_ADMIN).put("/api/v1/providers/openai/key", params={"tenant_id": "globex"},
                                       json={"api_key": SECRET}).json()["ok"] is True
    assert vault.read_tenant_row("globex", "provider:openai") is not None
    assert _client(ACME_ADMIN).get("/api/v1/providers/unknown-co").status_code in (404, 405)
    assert _client(ACME_ADMIN).put("/api/v1/providers/unknown-co/key", json={"api_key": SECRET}).status_code == 404


def test_the_platform_key_shows_as_the_fallback(vault, checks, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_ANTHROPIC_API_KEY", "sk-ant-platform")
    body = _client(ACME_ADMIN).get("/api/v1/providers").json()
    assert _row(body, "anthropic")["key_source"] == "platform" and _row(body, "anthropic")["platform_fallback"]
    assert "sk-ant-platform" not in json.dumps(body)


# --- the validation call -----------------------------------------------------


def _answer(status: int, body: Any = None) -> Any:
    return SimpleNamespace(status_code=status, text=json.dumps(body or {}))


def test_the_validation_call_per_provider() -> None:
    seen: List[Any] = []

    def request(method: str, url: str, **kw: Any) -> Any:
        seen.append((url, kw["headers"]))
        return _answer(200, {"data": [{"id": "gpt-5"}]})

    doc = ProviderKeyDocument(api_key="sk-x", organization="org-1")
    result = check_provider_key("openai", doc, request=request)
    assert result.ok and result.models == ("gpt-5",)
    assert seen[-1] == ("https://api.openai.com/v1/models",
                        {"Authorization": "Bearer sk-x", "OpenAI-Organization": "org-1"})
    check_provider_key("anthropic", ProviderKeyDocument(api_key="sk-ant"), request=request)
    assert seen[-1][1] == {"x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}
    check_provider_key("gemini", ProviderKeyDocument(api_key="g"), request=request)
    assert seen[-1][1] == {"x-goog-api-key": "g"}


def test_the_validation_call_reports_a_refusal_without_the_key() -> None:
    result = check_provider_key("openai", ProviderKeyDocument(api_key="sk-secret"),
                                request=lambda *a, **k: _answer(401))
    assert not result.ok and result.status_code == 401 and "sk-secret" not in result.message
    result = check_provider_key("openai", ProviderKeyDocument(api_key="sk-secret"),
                                request=lambda *a, **k: _answer(404))
    assert not result.ok and "404" in result.message


def test_an_own_endpoint_is_checked_only_from_the_tenants_process(monkeypatch) -> None:
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    doc = ProviderKeyDocument(api_key="sk", base_url="https://gw.example.com/v1")
    result = check_provider_key("openai", doc, request=lambda *a, **k: pytest.fail("no call from a shared process"))
    assert not result.ok and "seat" in result.message


def test_unpriced_models_on_an_own_endpoint() -> None:
    doc = ProviderKeyDocument(api_key="sk", base_url="https://gw.example.com/v1",
                              models={"my-llama": {"input_per_mtok": 0.1, "output_per_mtok": 0.2}})
    assert unpriced_models("openai", doc, ("my-llama", "gpt-4o-mini", "mystery-7b")) == ["mystery-7b"]
    assert unpriced_models("openai", ProviderKeyDocument(api_key="sk"), ("mystery-7b",)) == []

"""
Motet - Provider Key Resolver Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``resolve_provider_key`` looks principal, then tenant, then platform:
    a tenant's own ``provider:{p}`` key wins; the platform's key is used
    only when the tenant has none and its policy allows it; a row that
    cannot be read, or a key document that is not valid, fails rather than
    falling back. A tenant ``base_url`` is validated (https, no
    credentials, public addresses) and called only from a process bound to
    the tenant. A 401 or 403 on a tenant's own key fails the model command
    with ``ProviderKeyRejected`` and the platform's key is never read.

Dependencies:
    - motet.core.models.provider_keys: the resolver and its errors
    - motet.core.commands.builtin.model: model_inference and model_stream
      with a fake adapter that answers 401
    - motet_sdk.vault_ids: the ``motet.vault`` refusal for ``provider:*``

Usage:
    pytest tests/unit/core/models/test_provider_keys.py -q

Notes:
    - ``_FakeVault`` stands in for the process vault client's
      ``read_as_runtime``; it records every id read so a test can show the
      platform's key was never asked for.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.models import provider_keys as pk
from motet.core.models.provider_keys import (
    KeySource,
    ProviderKeyRefused,
    ProviderKeyRejected,
    raise_if_key_rejected,
    rejected_status,
    resolve_provider_key,
    validate_base_url,
)


class _FakeVault:
    def __init__(self, rows: Optional[Dict[Tuple[Optional[str], str], Dict[str, Any]]] = None,
                 failing: Optional[str] = None) -> None:
        self.rows = rows or {}
        self.failing = failing
        self.reads: List[Tuple[Optional[str], str]] = []

    def read_as_runtime(self, credential_key: str, *, tenant_id: Optional[str], project_id: Optional[str] = None):
        self.reads.append((tenant_id, credential_key))
        if self.failing and credential_key == self.failing:
            return None, "timeout after 15s reaching the vault"
        row = self.rows.get((tenant_id, credential_key))
        return (dict(row), "") if row else (None, "")


def _cfg(**keys: str) -> SimpleNamespace:
    return SimpleNamespace(**{**{f"{p}_api_key": None for p in pk.KNOWN_PROVIDERS}, **keys})


def _public(host: str, port: int, **kw: Any):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _private(host: str, port: int, **kw: Any):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]


TENANT_KEY = {"kind": "api_key", "api_key": "sk-acme-own-1234"}


# --- lookup order -----------------------------------------------------------


def test_the_tenants_own_key_wins_over_the_platforms() -> None:
    vault = _FakeVault({("acme", "provider:openai"): TENANT_KEY, (None, "openai_api_key"): {"api_key": "sk-platform"}})
    key = resolve_provider_key(tenant_id="acme", principal_id="u1", provider="openai", vault_client=vault, cfg=_cfg())
    assert key.key_source == KeySource.TENANT
    assert key.api_key == "sk-acme-own-1234" and key.last_four == "1234"
    assert key.adapter_credentials() == {"api_key": "sk-acme-own-1234", "openai_api_key": "sk-acme-own-1234"}
    assert (None, "openai_api_key") not in vault.reads


def test_with_no_tenant_key_the_platform_row_then_config_is_used() -> None:
    vault = _FakeVault({(None, "anthropic_api_key"): {"api_key": "sk-platform-row"}})
    key = resolve_provider_key(tenant_id="acme", provider="anthropic", vault_client=vault, cfg=_cfg())
    assert (key.key_source, key.api_key) == (KeySource.PLATFORM, "sk-platform-row")

    key = resolve_provider_key(tenant_id="acme", provider="xai", vault_client=_FakeVault(), cfg=_cfg(xai_api_key="sk-cfg"))
    assert (key.key_source, key.api_key) == (KeySource.PLATFORM, "sk-cfg")


def test_a_tenants_old_style_api_key_row_is_never_read() -> None:
    vault = _FakeVault({("acme", "xai_api_key"): {"api_key": "sk-tenant-old"}})
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="xai", vault_client=vault, cfg=_cfg())
    assert refused.value.reason == "no_key"
    assert ("acme", "xai_api_key") not in vault.reads


def test_the_platform_key_is_refused_when_the_policy_says_own_keys_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pk, "platform_fallback_allowed", lambda tenant_id, provider: provider != "openai")
    vault = _FakeVault({(None, "openai_api_key"): {"api_key": "sk-platform"}})
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="openai", vault_client=vault, cfg=_cfg(openai_api_key="sk-cfg"))
    assert refused.value.reason == "platform_not_allowed"
    assert "Credentials › Model keys" in str(refused.value)
    assert (None, "openai_api_key") not in vault.reads


def test_no_key_anywhere_is_refused() -> None:
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="gemini", vault_client=_FakeVault(), cfg=_cfg())
    assert refused.value.reason == "no_key"


def test_a_tenant_row_that_cannot_be_read_never_falls_back() -> None:
    vault = _FakeVault({(None, "openai_api_key"): {"api_key": "sk-platform"}}, failing="provider:openai")
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="openai", vault_client=vault, cfg=_cfg(openai_api_key="sk-cfg"))
    assert refused.value.reason == "unreadable"
    assert (None, "openai_api_key") not in vault.reads


def test_an_invalid_key_document_is_refused() -> None:
    vault = _FakeVault({("acme", "provider:openai"): {"kind": "azure_openai", "api_key": "x"}})
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="openai", vault_client=vault, cfg=_cfg(openai_api_key="sk"))
    assert refused.value.reason == "invalid_key_document"


def test_the_mock_provider_needs_no_key() -> None:
    with pytest.raises(ValueError):
        resolve_provider_key(tenant_id="acme", provider="mock", vault_client=_FakeVault(), cfg=_cfg())


def test_the_key_is_never_in_a_repr() -> None:
    key = resolve_provider_key(tenant_id="acme", provider="openai",
                               vault_client=_FakeVault({("acme", "provider:openai"): TENANT_KEY}), cfg=_cfg())
    assert "sk-acme" not in repr(key)
    assert "sk-acme" not in repr(pk.ProviderKeyDocument.model_validate(TENANT_KEY))


# --- base_url ---------------------------------------------------------------


@pytest.mark.parametrize("url, why", [
    ("http://gw.example.com/v1", "https"),
    ("https://user:pw@gw.example.com/v1", "credentials"),
    ("https://gw.example.com/v1?key=1", "query"),
    ("not a url", "https"),
    ("", "empty"),
])
def test_an_endpoint_must_be_plain_https(url: str, why: str) -> None:
    assert why in (validate_base_url(url, resolver=_public) or "")


def test_an_endpoint_must_resolve_to_public_addresses_only() -> None:
    assert validate_base_url("https://gw.example.com/v1", resolver=_public) is None
    assert "non-public" in validate_base_url("https://gw.example.com/v1", resolver=_private)
    assert "non-public" in validate_base_url("https://169.254.169.254/latest", resolver=socket.getaddrinfo)


def _endpoint_vault() -> _FakeVault:
    return _FakeVault({("acme", "provider:openai"): {**TENANT_KEY, "base_url": "https://gw.example.com/v1",
                                                     "organization": "org-1", "project": "proj-1"}})


def test_a_tenant_endpoint_is_called_only_from_the_tenants_own_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="openai", vault_client=_endpoint_vault(), cfg=_cfg())
    assert refused.value.reason == "endpoint_needs_seat"

    # Readiness (the models list, the Providers tab) still says whose key it is.
    assert pk.key_status(tenant_id="acme", provider="openai", vault_client=_endpoint_vault(), cfg=_cfg()) == (KeySource.TENANT, None)


def test_a_tenant_endpoint_is_validated_again_before_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "https://api.example.com/api/v1/vault/resolve")
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    monkeypatch.setattr(pk, "validate_base_url", lambda url, **kw: "'gw.example.com' resolves to a non-public address (10.0.0.5)")
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="openai", vault_client=_endpoint_vault(), cfg=_cfg())
    assert refused.value.reason == "endpoint_refused"

    monkeypatch.setattr(pk, "validate_base_url", lambda url, **kw: None)
    key = resolve_provider_key(tenant_id="acme", provider="openai", vault_client=_endpoint_vault(), cfg=_cfg())
    assert key.adapter_credentials()["base_url"] == "https://gw.example.com/v1"
    assert (key.organization, key.project) == ("org-1", "proj-1")


def test_tenant_model_prices_ride_on_the_key() -> None:
    vault = _FakeVault({("acme", "provider:openai"): {
        **TENANT_KEY, "models": {"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}}})
    key = resolve_provider_key(tenant_id="acme", provider="openai", vault_client=vault, cfg=_cfg())
    assert key.price_for("my-llama").output_per_mtok == 0.6
    assert key.price_for("gpt-5") is None


# --- a provider rejecting the key --------------------------------------------


class AuthenticationError(Exception):
    status_code = 401


class PermissionDeniedError(Exception):
    pass


@pytest.mark.parametrize("error, status", [
    (AuthenticationError("bad key"), 401),
    (PermissionDeniedError("no"), 403),
    (RuntimeError("Openai stream error (AuthenticationError): Error code: 401 - invalid key"), 401),
    (RuntimeError("Error code: 403 - {'error': 'forbidden'}"), 403),
    (RuntimeError("401 UNAUTHENTICATED. API key not valid"), 401),
    (RuntimeError("Error code: 429 - rate limited"), None),
    (RuntimeError("context length 40100 exceeded"), None),
])
def test_rejected_status_reads_sdk_errors_and_stream_messages(error: Exception, status: Optional[int]) -> None:
    assert rejected_status(error) == status


def test_a_wrapped_rejection_is_found_on_the_cause() -> None:
    try:
        try:
            raise AuthenticationError("bad")
        except AuthenticationError as inner:
            raise RuntimeError("adapter call failed") from inner
    except RuntimeError as outer:
        assert rejected_status(outer) == 401


def test_only_a_tenant_or_principal_key_becomes_provider_key_rejected() -> None:
    tenant = pk.ResolvedProviderKey(provider="openai", key_source=KeySource.TENANT, api_key="sk-1234")
    platform = pk.ResolvedProviderKey(provider="openai", key_source=KeySource.PLATFORM, api_key="sk-plat")
    with pytest.raises(ProviderKeyRejected) as rejected:
        raise_if_key_rejected(AuthenticationError("bad"), tenant)
    assert rejected.value.status_code == 401 and "OpenAI rejected" in str(rejected.value)
    raise_if_key_rejected(AuthenticationError("bad"), platform)  # the operator's problem, not re-labelled
    raise_if_key_rejected(RuntimeError("Error code: 429"), tenant)


# --- the model commands ------------------------------------------------------


class _RejectingAdapter:
    provider = "openai"
    adapter_name = "responses"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: Any) -> Any:
        self.calls += 1
        raise AuthenticationError("Error code: 401 - Incorrect API key provided")

    def stream(self, request: Any):
        self.calls += 1
        from motet.core.types import ErrorEvent

        yield ErrorEvent(error_type="AuthenticationError", message="Error code: 401 - Incorrect API key provided")


class _Selection:
    adapter_name = "responses"
    provider = "openai"
    source = "test"


def _patch_model_command(monkeypatch: pytest.MonkeyPatch, vault: _FakeVault, adapter: Any) -> List[Dict[str, Any]]:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.models.adapters import adapter_registry

    fake = SimpleNamespace(
        tenant_id="acme", principal_id="u1", project_id="default", task_id="t1", conversation_id="c1",
        command_id="cmd1", metadata={}, stream_key="acme:task:t1:response", _command=None,
        _worker_context={"vault_client": vault},
        stream_event=lambda *a, **k: None, flush_token_buffer=lambda **k: None,
    )
    built: List[Dict[str, Any]] = []
    monkeypatch.setattr(model_mod, "get_motet_context", lambda: fake)
    monkeypatch.setattr(model_mod, "_check_budget_before_inference", lambda *a, **k: None)
    monkeypatch.setattr(model_mod, "_ensure_request_context_identity", lambda **k: k.get("request_context"))
    monkeypatch.setattr(model_mod, "_apply_model_profile_name", lambda **k: k.get("request_context"))
    monkeypatch.setattr(model_mod, "_build_request_context_for_multimodal", lambda **k: k.get("request_context"))
    monkeypatch.setattr(model_mod, "_select_adapter_and_effective_model_settings",
                        lambda **k: (_Selection(), {"model_name": "gpt-5"}, None, None))
    monkeypatch.setattr(model_mod, "_apply_builtin_tools", lambda **k: (k["canonical_tools"], False, [], False))
    monkeypatch.setattr(adapter_registry, "build", lambda *a, **k: built.append(k["credentials"]) or adapter)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client",
                        lambda: SimpleNamespace(close=lambda: None))
    return built


def test_a_rejected_tenant_key_fails_inference_and_never_reaches_the_platform_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ModelInferenceData
    from motet.core.types import Message

    vault = _FakeVault({("acme", "provider:openai"): TENANT_KEY, (None, "openai_api_key"): {"api_key": "sk-platform"}})
    adapter = _RejectingAdapter()
    built = _patch_model_command(monkeypatch, vault, adapter)

    with pytest.raises(ProviderKeyRejected) as rejected:
        model_mod.model_inference.__wrapped__(ModelInferenceData(
            messages=[Message(role="user", content="hi")],
            model_settings={"provider": "openai", "model_name": "gpt-5"},
        ))

    assert rejected.value.status_code == 401
    assert adapter.calls == 1
    assert [c["api_key"] for c in built] == ["sk-acme-own-1234"]
    assert (None, "openai_api_key") not in vault.reads


def test_a_rejected_tenant_key_fails_a_stream_the_same_way(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ModelStreamData
    from motet.core.types import Message

    vault = _FakeVault({("acme", "provider:openai"): TENANT_KEY, (None, "openai_api_key"): {"api_key": "sk-platform"}})
    adapter = _RejectingAdapter()
    built = _patch_model_command(monkeypatch, vault, adapter)

    with pytest.raises(ProviderKeyRejected):
        model_mod.model_stream.__wrapped__(ModelStreamData(
            messages=[Message(role="user", content="hi")],
            stream_key="acme:task:t1:response",
            model_settings={"provider": "openai", "model_name": "gpt-5"},
        ))

    assert adapter.calls == 1 and len(built) == 1
    assert (None, "openai_api_key") not in vault.reads


# --- the SDK refusal -----------------------------------------------------------


def test_motet_vault_refuses_provider_keys_on_every_method() -> None:
    from motet_sdk.vault_ids import is_provider_credential, vault_platform_refusal

    assert is_provider_credential("provider:openai")
    for method in ("get_credential", "store_credential", "delete_credential"):
        assert "model commands" in (vault_platform_refusal(method, "provider:openai") or "")
    assert vault_platform_refusal("get_api_key", "xai") is not None  # the platform's own xAI key
    assert vault_platform_refusal("get_credential", "weather_api_key") is None


@pytest.mark.parametrize("message", [
    "No Anthropic key is configured for this organization or the platform. An admin can add one in Manage, under Credentials › Model keys.",
    "This organization uses its own xAI key and has none set. An admin can add one in Manage, under Credentials › Model keys.",
    "This organization's allowance for the platform's model keys is used up for this period. An admin can add the "
    "organization's own OpenAI key in Manage, under Credentials › Model keys.",
])
def test_the_person_chatting_is_told_which_key_is_missing(message: str) -> None:
    from motet.core.commands.public_errors import PublicErrorCode, public_error_for

    # A turn's failure crosses workers as text, with the command's own words around the refusal.
    err = public_error_for(f"core.model_stream failed: ProviderKeyRefused: {message} (task t-1)", default=PublicErrorCode.TURN_FAILED)
    assert err.code is PublicErrorCode.MODEL_KEY_NEEDED and err.message == message and not err.retryable

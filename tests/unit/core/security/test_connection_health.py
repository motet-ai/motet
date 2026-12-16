"""
Motet - Connection health: which connections need reconnecting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    The organization's index of connections that need reconnecting, and
    the token code that keeps it: a validation that fails stores the
    tokens with the mark (on the row and in the index; before, the mark
    was dropped on the very store meant to set it), new tokens clear it,
    a refresh the provider refuses (4xx) marks it and one that failed for
    another reason does not (the row and the index marked by the one
    writer, store_tokens), and deleting the tokens clears it. The index
    never holds a token.

Dependencies:
    - motet.core.security.connection_health
    - motet.core.security.oauth_manager (built with __new__ over an in-memory vault)
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/security/test_connection_health.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from motet.core.security import connection_health as health
from motet.core.security.oauth_manager import OAuthManager, _make_oauth_tokens_key
from motet.core.security.lockbox_templates import TemplateSignIn
from tests.fixtures.memory_redis import MemoryRedis

TOKENS = {"access_token": "at-secret", "refresh_token": "rt-secret", "expires_at": "2026-10-27T00:00:00"}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    return client


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], **_kw: Any) -> None:
        self.rows[credential_key] = dict(credential_data)

    def get_credential(self, *, credential_key: str, **_kw: Any) -> Optional[Dict[str, Any]]:
        return self.rows.get(credential_key)

    def delete_credential(self, *, credential_key: str, **_kw: Any) -> bool:
        return self.rows.pop(credential_key, None) is not None


def _manager() -> OAuthManager:
    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = _Vault()  # type: ignore[assignment]
    return manager


def test_the_index_keeps_the_first_time_and_clears(redis: MemoryRedis) -> None:
    health.mark_needs_reconnect("acme", "github", "default", "ada", reason=health.REASON_REFRESH_REFUSED)
    first = health.needs_reconnect("acme")[0]["since"]
    health.mark_needs_reconnect("acme", "github", "default", "ada", reason=health.REASON_VALIDATION_FAILED)
    health.mark_needs_reconnect("acme", "google_workspace", "research", "bob", reason=health.REASON_REFRESH_REFUSED)
    entries = health.needs_reconnect("acme")
    assert [(e["server_id"], e["project_id"], e["principal_id"], e["reason"]) for e in entries] == [
        ("github", "default", "ada", "refresh_refused"), ("google_workspace", "research", "bob", "refresh_refused")]
    assert entries[0]["since"] == first
    assert health.needs_reconnect("globex") == []
    health.clear("acme", "github", "default", "ada")
    assert [e["principal_id"] for e in health.needs_reconnect("acme")] == ["bob"]


def test_a_write_that_fails_never_reaches_the_token_code(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down:
        def __getattr__(self, name: str) -> Any:
            raise ConnectionError("valkey down")

    health.mark_needs_reconnect("acme", "github", "default", "ada", reason="x", redis=_Down())
    health.clear("acme", "github", "default", "ada", redis=_Down())


def test_a_failed_validation_marks_and_new_tokens_clear(redis: MemoryRedis) -> None:
    manager = _manager()
    key = _make_oauth_tokens_key("github", "acme", "default", "ada")
    asyncio.run(manager.store_tokens(server_id="github", tokens=TOKENS, principal_id="ada", tenant_id="acme",
                                     project_id="default", needs_reconnect=True))
    assert manager.vault_client.rows[key]["_needs_reauth"] is True  # type: ignore[attr-defined]
    assert [e["reason"] for e in health.needs_reconnect("acme")] == ["validation_failed"]
    assert "secret" not in str(redis.hgetall("acme:connections:needs_reconnect"))
    asyncio.run(manager.store_tokens(server_id="github", tokens={**TOKENS, "_needs_reauth": True}, principal_id="ada",
                                     tenant_id="acme", project_id="default"))
    assert "_needs_reauth" not in manager.vault_client.rows[key]  # type: ignore[attr-defined]
    assert health.needs_reconnect("acme") == []


@pytest.mark.parametrize("status, marked", [(400, True), (401, True), (503, False)])
def test_a_refused_refresh_marks_and_a_failing_provider_does_not(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
                                                                 status: int, marked: bool) -> None:
    manager = _manager()
    asyncio.run(manager.store_tokens(server_id="github", tokens=TOKENS, principal_id="ada", tenant_id="acme",
                                     project_id="default"))
    # The sign-in is read from the service's definition (``lockbox_services.sign_in``).
    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda entry, tenant_id=None: TemplateSignIn(auth_url="https://provider.example/auth",
                                                     token_url="https://provider.example/token"))
    monkeypatch.setattr(manager, "platform_client", lambda server_id: {"client_id": "c", "client_secret": "s"})

    async def _token_request(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        assert record["token_endpoint"] == "https://provider.example/token" and record["client"]["client_id"] == "c"
        return status, {}, '{"error": "invalid_grant"}'

    monkeypatch.setattr("motet.core.mcp.remote_oauth.token_request", _token_request)
    with pytest.raises(ValueError):
        asyncio.run(manager.refresh_tokens("github", principal_id="ada", tenant_id="acme", project_id="default"))
    assert bool(health.needs_reconnect("acme")) is marked
    # The row and the index agree: a refused refresh marks both (one writer, store_tokens).
    row = manager.vault_client.rows[_make_oauth_tokens_key("github", "acme", "default", "ada")]  # type: ignore[attr-defined]
    assert bool(row.get("_needs_reauth")) is marked
    if marked:
        assert health.needs_reconnect("acme")[0]["reason"] == "refresh_refused"


def test_deleting_the_tokens_clears_the_mark(redis: MemoryRedis) -> None:
    manager = _manager()
    asyncio.run(manager.store_tokens(server_id="github", tokens=TOKENS, principal_id="ada", tenant_id="acme",
                                     project_id="default", needs_reconnect=True))
    asyncio.run(manager.delete_tokens("github", principal_id="ada", tenant_id="acme", project_id="default"))
    assert health.needs_reconnect("acme") == []
    rows: List[Any] = list(manager.vault_client.rows)  # type: ignore[attr-defined]
    assert rows == []

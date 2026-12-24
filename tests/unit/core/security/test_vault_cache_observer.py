"""
Motet - Vault cache observer tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A process's vault client caches credentials for five minutes. Another
    process's write (an OAuth callback, refresh or revoke among them)
    reaches it only as ``vault.credential_changed``, which the vault service
    publishes on every store and delete, so every process that consumes the
    event bus must register ``VaultCacheObserver``, and the observer must
    evict the changed row whatever process published it.

Dependencies:
    - motet.core.security.vault_cache_observer: the observer and its registration
    - motet.core.security.vault_client: the per-process cache
    - motet.core.workers.event_observer_manager: ``start_event_observers``

Usage:
    pytest tests/unit/core/security/test_vault_cache_observer.py -q

Notes:
    - No Redis: the vault service is a stub and the manager never consumes.
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.security import vault_client as vault_client_module
from motet.core.security.oauth_manager import _make_oauth_tokens_key
from motet.core.security.vault_cache_observer import VaultCacheObserver
from motet.core.security.vault_record import VAULT_CHANGED_EVENT
from motet.core.workers import event_observer_manager
from motet.core.workers.observers import Event


class _StubManager:
    def __init__(self) -> None:
        self.observers: List[Any] = []
        self.started = False

    def register_observer(self, observer: Any) -> None:
        if observer not in self.observers:
            self.observers.append(observer)

    async def start_consuming(self) -> None:
        self.started = True


@pytest.fixture
def cached_client(monkeypatch: pytest.MonkeyPatch) -> vault_client_module.VaultClient:
    """This process's vault client, holding acme/alice's Google tokens in its local cache."""
    monkeypatch.setattr(vault_client_module, "DistributedVaultService", lambda: object())
    client = vault_client_module.VaultClient()
    key = _make_oauth_tokens_key("google_workspace", "acme", "default", "alice")
    client._store_in_cache(client._make_cache_key("alice", key, tenant_id="acme", project_id="default"),
                           {"access_token": "old"})
    monkeypatch.setattr(vault_client_module, "get_vault_client", lambda config=None: client)
    return client


@pytest.mark.asyncio
async def test_every_process_that_consumes_the_bus_registers_the_vault_cache_observer(monkeypatch: pytest.MonkeyPatch) -> None:
    """API, workers and seats all start the bus through ``start_event_observers``; each holds its own cache."""
    manager = _StubManager()
    monkeypatch.setattr(event_observer_manager, "get_event_observer_manager", lambda: manager)

    await event_observer_manager.start_event_observers()

    assert manager.started
    assert [type(o) for o in manager.observers] == [VaultCacheObserver]


@pytest.mark.parametrize("action", ["stored", "deleted"])
def test_a_vault_change_from_any_process_evicts_the_cached_tokens(
    cached_client: vault_client_module.VaultClient, action: str
) -> None:
    """A callback or refresh (stored) and a revoke (deleted) are vault writes; the observer evicts on each."""
    observer = VaultCacheObserver()
    key = _make_oauth_tokens_key("google_workspace", "acme", "default", "alice")
    event = Event(event_type=VAULT_CHANGED_EVENT, source="vault_service",
                  data={"credential_id": key, "tenant_id": "acme", "action": action})

    assert event.matches_filter(observer.get_event_filter())
    observer.on_event(event)
    assert cached_client._local_cache == {}


def test_an_mcp_auth_event_is_not_the_observers_to_handle() -> None:
    """``mcp.auth_updated`` / ``mcp.auth_revoked`` drive MCP instances; the vault write already published its change."""
    observer = VaultCacheObserver()
    for kind in ("mcp.auth_updated", "mcp.auth_revoked"):
        assert not Event(event_type=kind, source="oauth_manager", data={}).matches_filter(observer.get_event_filter())


def test_a_seats_vault_client_cache_is_evicted_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a seat ``get_vault_client`` is the HTTP client; the observer evicts its process-wide cache."""
    from motet.core.security import seat_vault_client as hv

    hv.reset_http_vault_cache()
    key = _make_oauth_tokens_key("google_workspace", "acme", "default", "alice")
    hv._cache_put(hv._cache_key("http://api/resolve", "sl_lease", key, "default", "alice", ""), {"access_token": "old"})
    monkeypatch.setattr(vault_client_module, "get_vault_client", lambda config=None: hv.HttpVaultClient(
        resolve_url="http://api/resolve", auth_token="sl_lease"))

    VaultCacheObserver().on_event(Event(event_type=VAULT_CHANGED_EVENT, source="vault_service", data={
        "credential_id": key, "tenant_id": "acme", "action": "deleted",
    }))
    assert hv.reset_http_vault_cache() == 0


def _key_service(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    from motet.core.security import encryption_service

    cleared: List[Any] = []
    monkeypatch.setattr(encryption_service, "_encryption_service",
                        type("Keys", (), {"clear_key_cache": lambda self, tenant_id=None: cleared.append(tenant_id)})())
    return cleared


@pytest.mark.parametrize("credential_id", ["encryption:tenant:acme", "encryption:tenant:acme:v1"])
def test_a_changed_key_row_current_or_kept_drops_the_tenants_cached_keys(
        monkeypatch: pytest.MonkeyPatch, credential_id: str) -> None:
    cleared = _key_service(monkeypatch)
    monkeypatch.setattr(vault_client_module, "get_vault_client",
                        lambda config=None: type("Client", (), {"evict_credential": lambda self, key: 0})())
    VaultCacheObserver().on_event(Event(event_type=VAULT_CHANGED_EVENT, source="vault_service", data={
        "credential_id": credential_id, "tenant_id": "acme", "action": "stored",
    }))
    assert cleared == ["acme"]


def test_a_process_that_missed_events_reads_its_key_rows_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rotation it did not hear must not be served from the key cache for the rest of its bound."""
    cleared = _key_service(monkeypatch)
    monkeypatch.setattr(vault_client_module, "existing_vault_client", lambda: None)
    VaultCacheObserver().on_events_missed("acme")
    VaultCacheObserver().on_events_missed(None)
    assert cleared == ["acme", None]


@pytest.mark.parametrize("home, credential_id, channels", [
    # A tenant's KEK: its own channel, and the platform's, where the platform workers hear it.
    ("acme", "encryption:tenant:acme", ["acme:events:channel", "motet:events:channel"]),
    # The shared MCP discovery identity's KEK: its channel is the platform's, so the change is announced once.
    ("discovery-tenant", "encryption:tenant:discovery-tenant", ["motet:events:channel"]),
    ("acme", "github_api_key", ["acme:events:channel"]),
])
def test_a_change_is_announced_once_on_each_channel_that_hears_it(
        monkeypatch: pytest.MonkeyPatch, home: str, credential_id: str, channels: List[str]) -> None:
    from motet.core.distributed.tenant_keys import event_bus_channel
    from motet.core.security.vault_service import DistributedVaultService
    from motet.core.workers import events

    published: List[Any] = []
    monkeypatch.setattr(events.global_bus, "publish", lambda event: published.append(event))
    service = DistributedVaultService.__new__(DistributedVaultService)
    service._announce_change(home, credential_id, "stored")
    assert [event_bus_channel(e["data"]["tenant_id"]) for e in published] == channels

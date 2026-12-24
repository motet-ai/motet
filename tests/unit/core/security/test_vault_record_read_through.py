"""
Motet - Vault record read-through tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The vault with Postgres as its record and Valkey as a read-through copy,
    on a MemoryRedis and the in-memory record: a cold cache fills from the
    record and the next read stays in Valkey; an update, a delete and a KEK
    rotation drop the Valkey copy and announce the change; a read that
    raced a write cannot put the old row back; after a Valkey flush every
    credential (tenant KEKs included) is still readable and no second KEK
    is minted; the change event evicts every in-process copy; a process
    keeps a read in memory only when it hears that row's change event; and
    a master-key holder without a database URL reaches the record through
    the API's signed ``/api/v1/vault/record``.

Dependencies:
    - tests.fixtures.memory_redis: MemoryRedis, pin_redis_manager
    - tests.fixtures.memory_vault_record: the per-test record (unit conftest)
    - motet.core.security: vault_service, vault_record, vault_client,
      vault_cache_observer, encryption_service
    - fastapi.testclient: the record endpoint

Usage:
    pytest tests/unit/core/security/test_vault_record_read_through.py -q

Notes:
    - ``flush`` empties the MemoryRedis as FLUSHALL would.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from typing import Any, Dict, List

import pytest

from motet.core.security import vault_cache_observer, vault_record
from motet.core.security.vault_service import (
    VAULT_CHANGED_EVENT,
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
    DistributedVaultService,
)
from tests.fixtures.memory_redis import MemoryRedis

MASTER_KEY = "test-master-key-for-unit-tests"


@pytest.fixture
def memory_service(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_vault import memory_vault

    return memory_vault(monkeypatch)


@pytest.fixture
def redis(memory_service) -> MemoryRedis:
    return memory_service[1]


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    published: List[Dict[str, Any]] = []
    from motet.core.workers import events as events_module

    monkeypatch.setattr(events_module.global_bus, "publish", lambda event: published.append(event))
    return published


@pytest.fixture
def vault(memory_service, events: List[Dict[str, Any]]) -> DistributedVaultService:
    return memory_service[0]


def flush(store: MemoryRedis) -> None:
    store._data.clear()
    store._expires.clear()


def _store(vault: DistributedVaultService, credential_id: str, data: Dict[str, Any], *, tenant_id="acme",
           principal_id: str = "alice", scope: CredentialScope = CredentialScope.PRINCIPAL, **extra: Any) -> None:
    assert vault.store_credential(
        credential_id=credential_id, credential_data=data, credential_type=CredentialType.CUSTOM,
        scope=scope, principal_id=principal_id,
        tenant_id=tenant_id, **extra,
    )


def _read(vault: DistributedVaultService, credential_id: str, *, tenant_id="acme", principal_id: str = "alice"):
    response = vault.retrieve_credential(CredentialAccessRequest(
        principal_id=principal_id, tenant_id=tenant_id, credential_key=credential_id,
    ))
    return response.credential_data if response.success else None


# --- read-through -------------------------------------------------------------


def test_a_copy_under_a_replaced_master_key_is_read_past_and_replaced(vault, redis, _memory_vault_record, monkeypatch):
    from dataclasses import replace

    from motet.core.security.vault_service import VaultEncryption, row_binding, sealing_key_id

    _store(vault, "zoom_oauth", {"token": "t1"})
    assert _read(vault, "zoom_oauth") == {"token": "t1"}  # and Valkey has the copy under the old key
    row = _memory_vault_record.get("acme", "zoom_oauth")
    vault.encryption = VaultEncryption("another-master-key-after-the-replacement")
    _memory_vault_record.put(replace(row, encrypted_data=vault.encryption.encrypt_credential(
        {"token": "t1"}, row_binding("acme", "zoom_oauth", row.metadata))))
    assert _read(vault, "zoom_oauth") == {"token": "t1"}
    copy = redis.hgetall("acme:vault:credential:zoom_oauth")
    assert sealing_key_id({k if isinstance(k, str) else k.decode(): v if isinstance(v, str) else v.decode()
                           for k, v in copy.items()}["encrypted_data"]) == vault.encryption.key_id


def test_a_cold_cache_fills_from_the_record_and_the_next_read_stays_in_valkey(vault, redis, _memory_vault_record):
    _store(vault, "zoom_oauth", {"token": "t1"})
    assert not redis.exists("acme:vault:metadata:zoom_oauth")  # the write left no copy

    assert _read(vault, "zoom_oauth") == {"token": "t1"}
    assert _memory_vault_record.calls["get"] == 1
    assert redis.hgetall("acme:vault:credential:zoom_oauth")["encrypted_data"]
    assert redis.hgetall("acme:vault:metadata:zoom_oauth")["principal_id"] == "alice"

    assert _read(vault, "zoom_oauth") == {"token": "t1"}
    assert _memory_vault_record.calls["get"] == 1  # served from Valkey


def test_the_valkey_copy_is_the_records_bytes(vault, redis, _memory_vault_record):
    _store(vault, "zoom_oauth", {"token": "t1"})
    _read(vault, "zoom_oauth")
    row = _memory_vault_record.rows[("acme", "zoom_oauth")]
    assert redis.hgetall("acme:vault:credential:zoom_oauth") == {"encrypted_data": row.encrypted_data}
    assert redis.hgetall("acme:vault:metadata:zoom_oauth") == row.metadata


def test_an_expiring_credential_is_filled_with_its_remaining_time(vault, redis):
    _store(vault, "short", {"token": "t"}, expires_at=datetime.utcnow() + timedelta(seconds=120))
    _read(vault, "short")
    assert 0 < redis.ttl("acme:vault:metadata:short") <= 120
    assert 0 < redis.ttl("acme:vault:credential:short") <= 120


def test_a_half_cached_row_the_record_lacks_is_dropped(vault, redis):
    redis.hset("acme:vault:metadata:ghost", mapping={"principal_id": "alice", "scope": "principal"})
    assert _read(vault, "ghost") is None
    assert not redis.exists("acme:vault:metadata:ghost")


# --- explicit invalidation ----------------------------------------------------


def test_an_update_drops_the_valkey_copy_and_the_next_read_sees_it(vault, redis, events):
    _store(vault, "zoom_oauth", {"token": "t1"})
    assert _read(vault, "zoom_oauth") == {"token": "t1"}
    redis.set("motet:vault:locate:zoom_oauth", "acme")

    _store(vault, "zoom_oauth", {"token": "t2"})

    for key in ("acme:vault:metadata:zoom_oauth", "acme:vault:credential:zoom_oauth",
                "motet:vault:locate:zoom_oauth"):
        assert not redis.exists(key), key
    assert redis.get("acme:vault:gen:zoom_oauth") == "2"
    assert _read(vault, "zoom_oauth") == {"token": "t2"}
    changed = [e for e in events if e["kind"] == VAULT_CHANGED_EVENT]
    assert [e["data"] for e in changed] == [
        {"credential_id": "zoom_oauth", "tenant_id": "acme", "action": "stored"},
        {"credential_id": "zoom_oauth", "tenant_id": "acme", "action": "stored"},
    ]


def test_a_delete_drops_the_record_row_and_the_valkey_copy(vault, redis, events, _memory_vault_record):
    _store(vault, "zoom_oauth", {"token": "t1"})
    assert _read(vault, "zoom_oauth") == {"token": "t1"}

    assert vault.delete_credential("zoom_oauth", principal_id="alice", tenant_id="acme") is True

    assert ("acme", "zoom_oauth") not in _memory_vault_record.rows
    assert not redis.exists("acme:vault:metadata:zoom_oauth")
    assert not redis.exists("acme:vault:credential:zoom_oauth")
    assert _read(vault, "zoom_oauth") is None
    assert events[-1]["data"] == {"credential_id": "zoom_oauth", "tenant_id": "acme", "action": "deleted"}


def test_a_tenants_rows_deleted_in_bulk_are_forgotten_by_every_process(vault, redis, events, _memory_vault_record):
    """A tenant delete removes its rows with one statement; each row's copies go as a single delete's do."""
    kek = {"key": base64.b64encode(b"\x01" * 32).decode()}
    _store(vault, "encryption:tenant:acme", kek, principal_id="system", scope=CredentialScope.GLOBAL)
    _store(vault, "zoom_oauth", {"token": "t1"})
    assert _read(vault, "encryption:tenant:acme", principal_id="system") == kek  # cached in Valkey
    events.clear()
    ids = [cid for _home, cid in _memory_vault_record.list_ids(["acme"])]
    assert _memory_vault_record.delete_home("acme") == 2

    assert vault.forget_deleted_rows("acme", ids) == 0
    assert not redis.exists("acme:vault:credential:encryption:tenant:acme")
    # The KEK's change also goes to the platform channel (tenant None): the platform workers hear only that one.
    assert sorted((e["data"]["credential_id"], e["data"]["tenant_id"] or "", e["data"]["action"]) for e in events) == [
        ("encryption:tenant:acme", "", "deleted"), ("encryption:tenant:acme", "acme", "deleted"),
        ("zoom_oauth", "acme", "deleted")]


def test_a_platform_rows_change_goes_to_the_platform_channel(vault, events):
    _store(vault, "openai_api_key", {"api_key": "k"}, tenant_id=None, principal_id="",
           scope=CredentialScope.GLOBAL)
    assert events[-1]["data"]["tenant_id"] is None  # motet:events:channel: every process hears it


def test_a_kek_rotation_reaches_the_reader(vault, redis, events):
    """Storing a new KEK (old one kept as :v1) drops both rows' copies: no reader keeps the old KEK."""
    old = {"key": base64.b64encode(b"\x01" * 32).decode()}
    new = {"key": base64.b64encode(b"\x02" * 32).decode()}
    _store(vault, "encryption:tenant:acme", old, principal_id="system", scope=CredentialScope.GLOBAL)
    assert _read(vault, "encryption:tenant:acme", principal_id="system") == old

    _store(vault, "encryption:tenant:acme:v1", old, principal_id="system", scope=CredentialScope.GLOBAL)
    _store(vault, "encryption:tenant:acme", new, principal_id="system", scope=CredentialScope.GLOBAL)

    assert not redis.exists("acme:vault:credential:encryption:tenant:acme")
    assert _read(vault, "encryption:tenant:acme", principal_id="system") == new
    assert _read(vault, "encryption:tenant:acme:v1", principal_id="system") == old
    assert {e["data"]["credential_id"] for e in events} == {"encryption:tenant:acme", "encryption:tenant:acme:v1"}


def test_a_read_that_raced_a_write_cannot_put_the_old_row_back(vault, redis, _memory_vault_record):
    _store(vault, "zoom_oauth", {"token": "t1"})
    seen_generation = redis.get("acme:vault:gen:zoom_oauth")
    stale = _memory_vault_record.get("acme", "zoom_oauth")  # a reader fetched the record here...

    _store(vault, "zoom_oauth", {"token": "t2"})  # ...a writer changed it...
    vault._fill_row(stale, seen_generation)  # ...and the reader's fill arrives late.

    assert not redis.exists("acme:vault:credential:zoom_oauth")
    assert _read(vault, "zoom_oauth") == {"token": "t2"}


def test_a_read_that_raced_a_delete_cannot_revive_the_row(vault, redis, _memory_vault_record):
    _store(vault, "zoom_oauth", {"token": "t1"})
    seen_generation = redis.get("acme:vault:gen:zoom_oauth")
    stale = _memory_vault_record.get("acme", "zoom_oauth")

    vault.delete_credential("zoom_oauth", principal_id="alice", tenant_id="acme")
    vault._fill_row(stale, seen_generation)

    assert _read(vault, "zoom_oauth") is None


# --- Valkey loss --------------------------------------------------------------


def test_after_a_valkey_flush_every_credential_is_still_readable(vault, redis):
    rows = {
        ("acme", "zoom_oauth"): {"token": "acme-zoom"},
        ("globex", "zoom_oauth"): {"token": "globex-zoom"},
        ("acme", "encryption:tenant:acme"): {"key": base64.b64encode(b"\x07" * 32).decode()},
        (None, "openai_api_key"): {"api_key": "platform-openai"},
        (None, "platform:user_grant_signing_key"): {"kid": "k1"},
    }
    for (tenant, credential_id), data in rows.items():
        _store(vault, credential_id, data, tenant_id=tenant, principal_id="system", scope=CredentialScope.GLOBAL)
    for (tenant, credential_id), data in rows.items():
        assert _read(vault, credential_id, tenant_id=tenant, principal_id="system") == data

    flush(redis)

    for (tenant, credential_id), data in rows.items():
        assert _read(vault, credential_id, tenant_id=tenant, principal_id="system") == data, credential_id
    listed = {c.credential_id for c in vault.list_credentials("system", include_all=True)}
    assert listed == {credential_id for _, credential_id in rows}


def test_after_a_flush_the_tenant_kek_is_the_same_key_not_a_new_one(vault, redis):
    from motet.core.security.encryption_service import EncryptionService

    service = EncryptionService(vault_service=vault)
    first = service.get_tenant_key("acme")
    flush(redis)

    again = EncryptionService(vault_service=vault).get_tenant_key("acme")

    assert again == first


def test_a_tenant_caller_after_a_flush_still_cannot_reach_another_tenants_row(vault, redis):
    _store(vault, "zoom_oauth", {"token": "globex"}, tenant_id="globex")
    flush(redis)
    assert _read(vault, "zoom_oauth", tenant_id="acme") is None
    # The tenantless platform caller finds it through the record's locator.
    assert _read(vault, "zoom_oauth", tenant_id=None) == {"token": "globex"}
    assert redis.get("motet:vault:locate:zoom_oauth") == "globex"


def test_a_tenant_kek_is_minted_once_even_when_two_processes_race(vault):
    """The second minter's insert finds the first's row and uses that key."""
    from motet.core.security.encryption_service import EncryptionService

    first = EncryptionService(vault_service=vault)
    second = EncryptionService(vault_service=vault)
    real_exists = second._tenant_kek_row_exists
    checks: List[str] = []

    def _exists(tenant_id: str) -> bool:
        # The second minter checked before the first stored; afterwards it sees the row.
        checks.append(tenant_id)
        return False if len(checks) == 1 else real_exists(tenant_id)

    second._tenant_kek_row_exists = _exists  # type: ignore[method-assign]
    key = first.get_tenant_key("acme")

    assert second._generate_and_store_tenant_key("acme") == key
    assert vault.record.exists("acme", "encryption:tenant:acme")


# --- in-process copies ----------------------------------------------------------


def test_the_change_event_evicts_every_in_process_copy(monkeypatch: pytest.MonkeyPatch):
    from motet.core.security import encryption_service as encryption_module
    from motet.core.security import vault_client as vault_client_module
    from motet.core.security import user_grant_keys
    from motet.core.workers.observers import Event

    client = vault_client_module.VaultClient.__new__(vault_client_module.VaultClient)
    client._local_cache, client._cache_timestamps = {}, {}
    for principal in ("alice", "bob", ""):
        client._local_cache[(principal, "acme", "default", "zoom_oauth")] = {"token": "old"}
        client._cache_timestamps[(principal, "acme", "default", "zoom_oauth")] = 0.0
    client._local_cache[("alice", "acme", "default", "other")] = {"token": "keep"}
    monkeypatch.setattr(vault_client_module, "get_vault_client", lambda config=None: client)

    class _Keys:
        cleared: List[str] = []

        def clear_key_cache(self, tenant_id=None):
            self.cleared.append(tenant_id)

    keys = _Keys()
    monkeypatch.setattr(encryption_module, "_encryption_service", keys)
    resets: List[bool] = []
    monkeypatch.setattr(user_grant_keys, "reset_grant_key_cache", lambda: resets.append(True))

    observer = vault_cache_observer.VaultCacheObserver()
    for credential_id in ("zoom_oauth", "encryption:tenant:acme:v1", "platform:user_grant_signing_key"):
        observer.on_event(Event(event_type=VAULT_CHANGED_EVENT, source="vault_service", data={"credential_id": credential_id}))

    assert list(client._local_cache) == [("alice", "acme", "default", "other")]
    assert keys.cleared == ["acme"]
    assert resets == [True]


def test_the_seats_http_client_evicts_on_the_change_event(monkeypatch: pytest.MonkeyPatch):
    from motet.core.security import seat_vault_client as hv
    from motet.core.workers.observers import Event

    hv.reset_http_vault_cache()
    hv._cache_put(hv._cache_key("http://api/resolve", "sl_x", "zoom_oauth", "", "alice", ""), {"t": 1})
    client = hv.HttpVaultClient.__new__(hv.HttpVaultClient)
    monkeypatch.setattr("motet.core.security.vault_client.get_vault_client", lambda config=None: client)

    vault_cache_observer.VaultCacheObserver().on_event(
        Event(event_type=VAULT_CHANGED_EVENT, source="vault_service", data={"credential_id": "zoom_oauth"})
    )

    assert hv.reset_http_vault_cache() == 0


class _Manager:
    """An event observer manager on one instance (no plane routing): its wildcard hears every channel."""

    def __init__(self, channels, observers=()):
        from motet.core.workers.event_observer_manager import EventObserverManager

        self.channels = channels
        self.observers = list(observers)
        self.hears_tenant = EventObserverManager.hears_tenant.__get__(self)

    def listens_per_tenant(self) -> bool:
        return False


@pytest.mark.parametrize(
    "registered, channels, tenant, hears",
    [
        ("none", None, "acme", False),                                  # no observer: nothing evicts here
        ("elsewhere", None, "acme", False),                             # a manager rebuilt after a snapshot
        ("here", None, "acme", True),                                   # wildcard on one instance (the API)
        ("here", None, vault_cache_observer.UNKNOWN_HOME, True),
        ("here", ["motet:events:channel"], None, True),                 # platform worker, platform row
        ("here", ["motet:events:channel"], "acme", False),              # platform worker, tenant row
        ("here", ["acme:events:channel", "motet:events:channel"], "acme", True),  # acme's worker or manager
        ("here", ["acme:events:channel", "motet:events:channel"], "globex", False),
        ("here", ["acme:events:channel", "motet:events:channel"], vault_cache_observer.UNKNOWN_HOME, False),
    ],
)
def test_a_process_hears_a_rows_change_only_on_a_channel_it_subscribes_to(
    monkeypatch: pytest.MonkeyPatch, registered, channels, tenant, hears
):
    from motet.core.workers import event_observer_manager

    observer = vault_cache_observer.VaultCacheObserver() if registered != "none" else None
    monkeypatch.setattr(vault_cache_observer, "_vault_cache_observer", observer)
    manager = _Manager(channels, [observer] if registered == "here" else [])
    monkeypatch.setattr(event_observer_manager, "get_event_observer_manager", lambda: manager)
    assert vault_cache_observer.hears_vault_changes(tenant) is hears


def test_the_vault_client_keeps_a_read_only_when_its_process_hears_the_change(monkeypatch: pytest.MonkeyPatch):
    from motet.core.commands.base import CommandContext
    from motet.core.security import vault_client as vault_client_module
    from motet.core.security.vault_service import CredentialAccessResponse

    class _Service:
        calls = 0

        def retrieve_credential(self, request):
            _Service.calls += 1
            return CredentialAccessResponse(success=True, credential_data={"token": "t"})

    monkeypatch.setattr(vault_client_module, "DistributedVaultService", _Service)
    client = vault_client_module.VaultClient()
    context = CommandContext(task_id="t", conversation_id="", tenant_id="acme", principal_id="alice")
    heard: List[Any] = []

    monkeypatch.setattr(vault_cache_observer, "hears_vault_changes", lambda tenant: heard.append(tenant) or False)
    client.get_credential("zoom_oauth", context)
    client.get_credential("zoom_oauth", context)
    assert _Service.calls == 2 and heard == ["acme", "acme"]

    monkeypatch.setattr(vault_cache_observer, "hears_vault_changes", lambda tenant: True)
    client.get_credential("zoom_oauth", context)
    client.get_credential("zoom_oauth", context)
    assert _Service.calls == 3

    assert vault_client_module._row_home_tenant("openai_api_key", "acme") is None
    assert vault_client_module._row_home_tenant("platform:user_grant_signing_key", None) is None
    assert vault_client_module._row_home_tenant("zoom_oauth", None) == vault_cache_observer.UNKNOWN_HOME


# --- the API record, for master-key holders without a database URL -------------


def test_a_record_request_is_signed_with_the_master_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    body = b'{"op":"get"}'
    header = vault_record.sign_record_request(body, now=1_000_000)

    assert vault_record.verify_record_request(header, body, now=1_000_030)
    assert not vault_record.verify_record_request(header, b'{"op":"put"}', now=1_000_030)  # another body
    assert not vault_record.verify_record_request(header, body, now=1_000_000 + 600)  # too old
    assert not vault_record.verify_record_request(None, body)
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "another-stacks-key")
    assert not vault_record.verify_record_request(header, body, now=1_000_030)


@pytest.fixture
def api_record(monkeypatch: pytest.MonkeyPatch, _memory_vault_record):
    """An ``ApiVaultRecord`` whose HTTP calls reach the internal app in-process (the API's record is the memory one)."""
    from fastapi.testclient import TestClient

    from motet.core.tools import portal_http
    from motet.interfaces.internal_http import create_internal_app

    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    client = TestClient(create_internal_app())

    class _Response:
        def __init__(self, response):
            self.status_code, self.text = response.status_code, response.text

    def _request(method, url, *, timeout=None, headers=None, content=None, **_kwargs):
        return _Response(client.request(method, url.replace("http://motet-api:8010", ""), headers=headers,
                                        content=content))

    monkeypatch.setattr(portal_http, "portal_request", _request)
    return vault_record.ApiVaultRecord("http://motet-api:8010/api/v1/vault/record"), client


def test_the_record_endpoint_refuses_an_unsigned_or_missigned_request(api_record):
    _, client = api_record
    body = json.dumps({"op": "list", "homes": None}).encode()
    assert client.post("/api/v1/vault/record", content=body).status_code == 401
    bad = vault_record.sign_record_request(b"something else")
    assert client.post("/api/v1/vault/record", content=body,
                       headers={vault_record.RECORD_AUTH_HEADER: bad}).status_code == 401


def test_a_master_key_holder_without_a_database_reads_and_writes_through_the_api(
    api_record, redis, events, _memory_vault_record
):
    record, _ = api_record
    worker_vault = DistributedVaultService(record=record)  # a Compose worker's vault service

    _store(worker_vault, "zoom_oauth", {"token": "from-worker"})
    assert ("acme", "zoom_oauth") in _memory_vault_record.rows  # the API wrote the record
    assert _read(worker_vault, "zoom_oauth") == {"token": "from-worker"}

    flush(redis)
    assert _read(worker_vault, "zoom_oauth") == {"token": "from-worker"}  # filled through the API
    assert worker_vault.credential_exists("zoom_oauth", "acme")
    assert {c.credential_id for c in worker_vault.list_credentials("alice", tenant_id="acme")} == {"zoom_oauth"}
    assert worker_vault.delete_credential("zoom_oauth", principal_id="alice", tenant_id="acme")
    assert _memory_vault_record.rows == {}


def test_an_api_whose_record_is_another_api_refuses(api_record, monkeypatch: pytest.MonkeyPatch):
    record, client = api_record
    vault_record.set_vault_record(record)
    body = json.dumps({"op": "list", "homes": None}).encode()
    response = client.post("/api/v1/vault/record", content=body,
                           headers={vault_record.RECORD_AUTH_HEADER: vault_record.sign_record_request(body)})
    assert response.status_code == 503


def test_a_process_with_no_record_says_so(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MOTET_VAULT_DATABASE_URL", raising=False)
    monkeypatch.delenv("MOTET_VAULT_RECORD_URL", raising=False)
    with pytest.raises(vault_record.VaultRecordUnavailable):
        vault_record.record_from_env()
    monkeypatch.setenv("MOTET_VAULT_RECORD_URL", "http://motet-api:8010/api/v1/vault/record")
    assert isinstance(vault_record.record_from_env(), vault_record.ApiVaultRecord)
    monkeypatch.setenv("MOTET_VAULT_DATABASE_URL", "postgresql://u:p@db:5432/motet")
    assert isinstance(vault_record.record_from_env(), vault_record.PostgresVaultRecord)


# --- the migrator ---------------------------------------------------------------


def test_the_migrator_provisions_the_vault_login():
    from motet.core.audit.migrate import LOGINS

    assert ("motet_vault_service", "MOTET_VAULT_DB_PASSWORD", ("motet_vault_rw",), True) in LOGINS


# --- the write path when Valkey fails, and the backstop -------------------------


def test_an_invalidation_that_fails_once_is_retried_and_the_store_succeeds(vault, monkeypatch: pytest.MonkeyPatch):
    from motet.core.records import cache as records_cache

    monkeypatch.setattr(records_cache, "worker_sleep", lambda seconds: None)
    real = records_cache.invalidate
    attempts: List[int] = []

    def _flaky(redis: Any, generation_key: str, keys: Any) -> None:
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("valkey went away")
        real(redis, generation_key, keys)

    monkeypatch.setattr(records_cache, "invalidate", _flaky)
    _store(vault, "zoom_oauth", {"token": "t1"})
    assert len(attempts) == 3


def test_a_store_whose_invalidation_never_lands_is_reported_failed(vault, redis, events, monkeypatch,
                                                                   _memory_vault_record):
    from motet.core.records import cache as records_cache

    monkeypatch.setattr(records_cache, "worker_sleep", lambda seconds: None)
    _store(vault, "zoom_oauth", {"token": "t1"})
    assert _read(vault, "zoom_oauth") == {"token": "t1"}  # a Valkey copy exists

    def _down(redis: Any, generation_key: str, keys: Any) -> None:
        raise ConnectionError("valkey went away")

    monkeypatch.setattr(records_cache, "invalidate", _down)
    stored = vault.store_credential(
        credential_id="zoom_oauth", credential_data={"token": "t2"}, credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.PRINCIPAL, principal_id="alice",
        tenant_id="acme",
    )

    assert stored is False  # the caller retries
    assert _memory_vault_record.rows[("acme", "zoom_oauth")].encrypted_data  # the record holds the write
    assert events[-1]["data"]["action"] == "stored"  # in-process copies are still told
    assert 0 < redis.ttl("acme:vault:credential:zoom_oauth") <= records_cache.FILL_TTL_BACKSTOP_SECONDS
    assert vault.delete_credential("zoom_oauth", principal_id="alice", tenant_id="acme") is False


def test_every_filled_copy_carries_the_backstop_ttl(vault, redis):
    from motet.core.records.cache import FILL_TTL_BACKSTOP_SECONDS

    _store(vault, "zoom_oauth", {"token": "t1"})
    _read(vault, "zoom_oauth")
    for key in ("acme:vault:credential:zoom_oauth", "acme:vault:metadata:zoom_oauth"):
        assert 0 < redis.ttl(key) <= FILL_TTL_BACKSTOP_SECONDS


# --- the record listener is internal ---------------------------------------------


def test_only_the_internal_app_serves_the_vault_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.interfaces.api.v1 import vault as vault_api
    from motet.interfaces.internal_http import create_internal_app

    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    public = FastAPI()
    public.include_router(vault_api.router)
    body = b'{"op":"list","homes":null}'
    headers = {vault_record.RECORD_AUTH_HEADER: vault_record.sign_record_request(body)}

    assert TestClient(public).post("/api/v1/vault/record", content=body, headers=headers).status_code == 404
    internal = TestClient(create_internal_app())
    assert internal.post("/api/v1/vault/record", content=body, headers=headers).status_code == 200
    assert internal.get("/openapi.json").status_code == 404
    assert internal.get("/docs").status_code == 404


def test_the_public_app_does_not_serve_the_record_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from motet.interfaces.http import app

    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    body = b'{"op":"list","homes":null}'
    headers = {vault_record.RECORD_AUTH_HEADER: vault_record.sign_record_request(body)}
    response = TestClient(app).post("/api/v1/vault/record", content=body, headers=headers)
    assert response.status_code in (404, 405), response.status_code


def test_the_internal_listener_port_and_its_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    from motet import server

    monkeypatch.delenv("MOTET_VAULT_RECORD_PORT", raising=False)
    assert server.internal_port() == 8010
    monkeypatch.setenv("MOTET_VAULT_RECORD_PORT", "0")
    assert server.internal_port() == 0
    before = signal.getsignal(signal.SIGTERM)
    internal = server._InternalServer(server.uvicorn.Config("motet.interfaces.internal_http:app", port=8010))
    with internal.capture_signals():
        assert signal.getsignal(signal.SIGTERM) is before  # the public server owns signals


def test_the_api_record_waits_for_an_api_still_starting_then_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools import portal_http
    from motet.core.workers import concurrency_primitives

    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    monkeypatch.setattr(concurrency_primitives, "worker_sleep", lambda seconds: None)
    calls: List[int] = []

    class _Ok:
        status_code, text = 200, '{"result": [["acme", "zoom_oauth"]]}'

    def _starting(method, url, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("Name or service not known")
        return _Ok()

    monkeypatch.setattr(portal_http, "portal_request", _starting)
    record = vault_record.ApiVaultRecord("http://api:8010/api/v1/vault/record", connect_budget=60.0)
    assert record.list_ids(None) == [("acme", "zoom_oauth")]  # waited out the API's start
    assert len(calls) == 3

    def _down(method, url, **kwargs):
        calls.append(1)
        raise ConnectionError("refused")

    monkeypatch.setattr(portal_http, "portal_request", _down)
    down = vault_record.ApiVaultRecord("http://api:8010/api/v1/vault/record", connect_budget=2.0)
    calls.clear()
    with pytest.raises(vault_record.VaultRecordError):
        down.list_ids(None)
    tried = len(calls)
    assert tried > 1
    calls.clear()
    with pytest.raises(vault_record.VaultRecordError):
        down.list_ids(None)  # within the down window: one attempt, no wait
    assert len(calls) == 1

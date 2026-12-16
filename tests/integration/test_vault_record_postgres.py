"""
Motet - Vault record on Postgres and Valkey (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The vault with its real stores: ``PostgresVaultRecord`` against the test
    stack's Postgres (live rows only, insert-if-absent, the locator, delete),
    the vault service's read-through on a real Valkey (the generation-guarded
    fill script runs as Lua), every credential still readable after the
    Valkey database is flushed with the same tenant KEK, and the
    ``motet_vault_service`` login that
    reaches the vault's table and nothing else.

Dependencies:
    - psycopg, redis (the test stack's Postgres and Valkey)
    - motet.core.audit.migrate: upgrade, provision_logins
    - motet.core.security: vault_record, vault_service, encryption_service

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_vault_record_postgres.py -q

Notes:
    - Valkey database 14 is this file's own and is flushed; homes are unique
      per test, and the rows they wrote are deleted afterwards.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List
from urllib.parse import quote, urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_VAULT_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.security.vault_record import PostgresVaultRecord, VaultRow  # noqa: E402
from motet.core.security.vault_service import (  # noqa: E402
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
    DistributedVaultService,
)


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def home() -> Iterator[str]:
    name = f"vault-it-{uuid.uuid4().hex[:10]}"
    yield name
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM vault.credentials WHERE home LIKE %s", (f"{name}%",))
        conn.execute("DELETE FROM vault.credentials WHERE home = 'motet' AND credential_id LIKE %s", (f"{name}%",))


@pytest.fixture()
def record() -> Iterator[PostgresVaultRecord]:
    rec = PostgresVaultRecord(PG)
    yield rec
    rec._pool.close()


@pytest.fixture()
def valkey() -> Any:
    base = os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1")
    parts = urlsplit(base)
    client = redis_lib.Redis.from_url(urlunsplit(parts._replace(path="/14")), decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture()
def vault(monkeypatch: pytest.MonkeyPatch, valkey: Any, record: PostgresVaultRecord) -> DistributedVaultService:
    from motet.core.security import vault_service as vault_module
    from motet.core.workers import events as events_module

    monkeypatch.setattr(vault_module, "get_sync_redis_client", lambda client_id="default": valkey)
    monkeypatch.setattr(vault_module, "get_portal_redis_client", lambda client_id="default", sync_client=None: valkey)
    monkeypatch.setattr(events_module.global_bus, "publish", lambda event: None)
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", os.environ.get("MOTET_VAULT_MASTER_KEY") or "it-master-key")
    return DistributedVaultService(record=record)


def _row(home: str, credential_id: str, *, expires_at: Any = None, cipher: str = "ct") -> VaultRow:
    return VaultRow(home=home, credential_id=credential_id, encrypted_data=cipher,
                    metadata={"principal_id": "alice", "scope": "principal"}, expires_at=expires_at)


def test_the_record_keeps_rows_by_home_and_serves_live_ones(record: PostgresVaultRecord, home: str) -> None:
    other = f"{home}-b"
    assert record.put(_row(home, "zoom_oauth", cipher="a1"))
    assert record.put(_row(other, "zoom_oauth", cipher="b1"))
    assert record.put(_row(home, "old", expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))

    assert record.get(home, "zoom_oauth").encrypted_data == "a1"
    assert record.get(home, "zoom_oauth").metadata == {"principal_id": "alice", "scope": "principal"}
    assert record.get(home, "old") is None and record.exists(home, "old")  # expired: hidden, still there
    assert record.list_ids([home, other]) == [(home, "zoom_oauth"), (other, "zoom_oauth")]
    assert record.locate("zoom_oauth") == other  # most recently written tenant row

    assert record.put(_row(home, "zoom_oauth", cipher="a2"))  # an update
    assert record.get(home, "zoom_oauth").encrypted_data == "a2"
    assert record.locate("zoom_oauth") == home
    assert record.put(_row(home, "zoom_oauth", cipher="a3"), if_absent=True) is False
    assert record.get(home, "zoom_oauth").encrypted_data == "a2"

    assert record.delete(home, "zoom_oauth") is True
    assert record.get(home, "zoom_oauth") is None
    assert record.delete(home, "zoom_oauth") is False


def _store(vault: DistributedVaultService, credential_id: str, data: Dict[str, Any], tenant_id: Any) -> None:
    assert vault.store_credential(
        credential_id=credential_id, credential_data=data, credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.GLOBAL, principal_id="system",
        tenant_id=tenant_id,
    )


def _read(vault: DistributedVaultService, credential_id: str, tenant_id: Any) -> Any:
    response = vault.retrieve_credential(CredentialAccessRequest(
        principal_id="system", tenant_id=tenant_id, credential_key=credential_id,
    ))
    return response.credential_data if response.success else None


def test_a_valkey_flush_loses_no_credential_and_no_kek(vault: DistributedVaultService, valkey: Any,
                                                       home: str) -> None:
    from motet.core.security.encryption_service import EncryptionService

    tenant_b = f"{home}-b"
    platform_id = f"{home}-platform-row"
    rows = {(home, "zoom_oauth"): {"token": "a"}, (tenant_b, "zoom_oauth"): {"token": "b"},
            (None, platform_id): {"secret": "p"}}
    for (tenant, credential_id), data in rows.items():
        _store(vault, credential_id, data, tenant)
    kek = EncryptionService(vault_service=vault).get_tenant_key(home)

    for (tenant, credential_id), data in rows.items():
        assert _read(vault, credential_id, tenant) == data
    assert valkey.hgetall(f"{home}:vault:credential:zoom_oauth")  # filled by the Lua script

    valkey.flushdb()

    for (tenant, credential_id), data in rows.items():
        assert _read(vault, credential_id, tenant) == data, credential_id
    assert EncryptionService(vault_service=vault).get_tenant_key(home) == kek
    assert _read(vault, "zoom_oauth", f"{home}-c") is None  # another tenant still reads nothing


def test_the_real_fill_script_refuses_a_stale_row(vault: DistributedVaultService, valkey: Any, home: str) -> None:
    _store(vault, "zoom_oauth", {"token": "t1"}, home)
    seen = valkey.get(f"{home}:vault:gen:zoom_oauth")
    stale = vault.record.get(home, "zoom_oauth")
    _store(vault, "zoom_oauth", {"token": "t2"}, home)

    vault._fill_row(stale, seen)

    assert not valkey.exists(f"{home}:vault:credential:zoom_oauth")
    assert _read(vault, "zoom_oauth", home) == {"token": "t2"}


def _login_url(login: str, password: str) -> str:
    parts = urlsplit(PG)
    netloc = f"{quote(login)}:{quote(password)}@{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def test_the_vault_login_reaches_the_vault_table_and_nothing_else(monkeypatch: pytest.MonkeyPatch,
                                                                   home: str) -> None:
    from motet.core.audit.migrate import provision_logins

    password = uuid.uuid4().hex
    for name in ("MOTET_AUDIT_INGEST_DB_PASSWORD", "MOTET_AUDIT_API_DB_PASSWORD", "MOTET_AUDIT_RETENTION_DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MOTET_VAULT_DB_PASSWORD", password)
    assert provision_logins(PG) == ["motet_vault_service"]
    url = _login_url("motet_vault_service", password)

    rec = PostgresVaultRecord(url)
    assert rec.put(_row(home, "zoom_oauth"))
    assert rec.get(home, "zoom_oauth") is not None
    assert rec.delete(home, "zoom_oauth")
    refused: List[str] = []
    with psycopg.connect(url, autocommit=True) as conn:
        for statement in ("SELECT 1 FROM audit.command_events LIMIT 1",
                          "CREATE TABLE vault.sneaky (id int)",
                          "TRUNCATE vault.credentials"):
            try:
                conn.execute(statement)
            except psycopg.errors.InsufficientPrivilege:
                refused.append(statement)
    assert len(refused) == 3
    rec._pool.close()

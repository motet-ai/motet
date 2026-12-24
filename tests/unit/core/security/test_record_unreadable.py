"""
Motet - Unreadable Stored Record Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A record that is stored but does not decrypt is never "absent". Each
    store is given a record sealed for another key (so its AAD does not
    match where it lies) or under another master key, and must raise
    ``RecordUnreadable`` and log ``stored_record_unreadable`` with a
    non-empty reason, while an absent record still reads as absent:

    - the envelope helper names a failed AES-GCM tag (no empty message);
    - the S3 and Redis artifact stores (get, get_range, update_metadata);
    - a bundle package: ``fetch_package_bytes`` raises, the package route
      answers 500 ``record_unreadable`` (not 404), and a seat's fetch of
      such an answer raises instead of reading it as "no package";
    - the vault: ``retrieve_credential``, the resolve
      client, and the grant signing key, which is not minted over an
      unreadable or unreadable-for-any-reason row;
    - the API error handler renders ``RecordUnreadable`` as 500
      ``record_unreadable`` without the key or reason.

Dependencies:
    - pytest, structlog.testing.capture_logs, fastapi.testclient
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.memory_vault
    - tests.unit.core.artifacts.test_s3_artifact_store: S3 client, config and key-wrapping doubles

Usage:
    pytest tests/unit/core/security/test_record_unreadable.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from structlog.testing import capture_logs

from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.security.encryption_service import EncryptionError
from motet.core.security.envelope_helper import envelope_decrypt_bytes, envelope_encrypt_bytes
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService, DummyS3Config, FakeS3Client

pytestmark = pytest.mark.unit

SERVICE = DummyEncryptionService()


def _unreadable_logged(logs: List[Dict[str, Any]], store: str) -> Dict[str, Any]:
    (line,) = [e for e in logs if e["event"] == "stored_record_unreadable"]
    assert line["log_level"] == "error" and line["store"] == store and line["reason"] and line["key"]
    return line


# --- envelope helper ---


def test_a_wrong_aad_names_what_failed() -> None:
    sealed = envelope_encrypt_bytes(payload_bytes=b"x", tenant_id="acme", encryption_service=SERVICE,
                                    context="t", aad=b"right")
    with pytest.raises(EncryptionError) as raised:
        envelope_decrypt_bytes(sealed.envelope, SERVICE, context="t", aad=b"wrong")
    assert "wrong key or AAD" in str(raised.value) and "acme" in str(raised.value)


# --- S3 artifacts and bundle packages ---


def _s3_store() -> Any:
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore

    return S3ArtifactStore(service_name="unreadable_test", s3_client=FakeS3Client(), redis_client=MemoryRedis(),
                           config=DummyS3Config(), encryption_service=SERVICE)


def _swap_s3_object(store: Any, artifact_id: str, tenant: str) -> None:
    """Put another artifact's sealed object at ``artifact_id``'s key: its AAD names the other key."""
    other = store.put(payload=b"other", content_type="application/octet-stream", tenant_id=tenant,
                      principal_id=f"service:{tenant}")
    body = store._transport.get(store._load_metadata(other, tenant)["object_key"])
    store._put_object(store._load_metadata(artifact_id, tenant)["object_key"], body, content_type="application/json")


def test_an_s3_artifact_that_does_not_decrypt_raises_and_an_absent_one_is_none() -> None:
    store = _s3_store()
    artifact_id = store.put(payload=b"payload", content_type="application/octet-stream", tenant_id="acme",
                            principal_id="service:acme")
    _swap_s3_object(store, artifact_id, "acme")

    for read in (lambda: store.get(artifact_id, tenant_id="acme"),
                 lambda: store.get_range(artifact_id, 0, 3, tenant_id="acme"),
                 lambda: store.update_metadata(artifact_id, {"k": "v"}, tenant_id="acme")):
        with capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
            read()
        assert raised.value.store == "artifact" and "wrong key or AAD" in raised.value.reason
        _unreadable_logged(logs, "artifact")
    assert store.get("never-stored", tenant_id="acme") is None


def test_a_bundle_package_that_does_not_decrypt_raises_instead_of_reading_as_missing() -> None:
    from motet.core.bundles import bundle_registry as registry

    store = _s3_store()
    redis = store._redis
    record = registry.publish_package(redis, owner="acme", name="hosted-demo", bundle_version="v1",
                                      artifact_bytes=b"package bytes", store=store)
    _swap_s3_object(store, record.artifact_id, "acme")

    with pytest.raises(RecordUnreadable):
        registry.fetch_package_bytes(redis, "acme", "hosted-demo", "v1", store=store)
    assert registry.fetch_package_bytes(redis, "acme", "hosted-demo", "v2", store=store) is None


def test_the_package_route_answers_500_record_unreadable_not_404(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.core.bundles import bundle_registry as registry
    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_seat_lease_principal
    from motet.interfaces.api.shared.errors import register_error_handlers
    from motet.interfaces.api.v1 import deploy

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(registry, "get_package",
                        lambda *_a, **_k: SimpleNamespace(artifact_id="a1", artifact_sha256="unreadable-test"))

    def _unreadable(*_a: Any, **_k: Any) -> bytes:
        raise RecordUnreadable("artifact", "artifacts/tenant/acme/a1.json", "acme", "EncryptionError: wrong key or AAD")

    monkeypatch.setattr(registry, "_checked_bytes", _unreadable)
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(deploy.router)
    app.dependency_overrides[get_seat_lease_principal] = lambda: Principal(id="seat-1", tenant_id="acme")

    response = TestClient(app).get("/api/v1/deploy/hosted-demo/package", params={"bundle_version": "v1"})
    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "record_unreadable" and body["retryable"] is False
    assert "wrong key" not in body["detail"] and "a1" not in body["detail"]


def test_a_seat_raises_on_an_unreadable_package_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from motet.core.bundles import bundle_registry as registry

    answer = httpx.Response(500, json={"detail": "Stored data could not be read.", "code": "record_unreadable"})
    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", lambda *_a, **_k: answer)
    with pytest.raises(registry.BundleRegistryError) as raised:
        registry._fetch_as_seat("http://api/api/v1/deploy/b/package?bundle_version=v1", "acme", "b", "v1")
    assert raised.value.details["status"] == 500


# --- Valkey artifacts ---


def _redis_artifact_store(monkeypatch: pytest.MonkeyPatch, redis: MemoryRedis) -> Any:
    from tests.unit.core.artifacts.test_redis_artifact_store_encryption import _make_store

    return _make_store(monkeypatch, redis)


def test_a_valkey_artifact_that_does_not_decrypt_raises_from_every_read(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _redis_artifact_store(monkeypatch, redis)
    kept = store.put(payload={"a": 1}, tenant_id="acme", principal_id="p1", project_id="default")
    other = store.put(payload={"b": 2}, tenant_id="acme", principal_id="p1", project_id="default")
    redis.hset(f"acme:art:{kept}", mapping=redis.hgetall(f"acme:art:{other}"))

    for read in (lambda: store.get(kept, tenant_id="acme"),
                 lambda: store.get_metadata(kept, tenant_id="acme"),
                 lambda: store.get_range(kept, 0, 2, tenant_id="acme")):
        with capture_logs() as logs, pytest.raises(RecordUnreadable):
            read()
        _unreadable_logged(logs, "artifact")
    assert store.get("never-stored", tenant_id="acme") is None


# --- vault ---


def _store_then_reseal_under_another_master_key(vault: Any, record: Any, redis: MemoryRedis, credential_id: str,
                                                tenant_id: str = "acme") -> None:
    from motet.core.security.vault_record import VaultRow
    from motet.core.security.vault_service import CredentialScope, CredentialType, \
        VaultEncryption, row_binding

    assert vault.store_credential(credential_id=credential_id, credential_data={"token": "t"},
                                  credential_type=CredentialType.CUSTOM, scope=CredentialScope.TENANT,
                                  principal_id="alice",
                                  tenant_id=tenant_id)
    (home, row) = next(((k[0], r) for k, r in record.rows.items() if k[1] == credential_id))
    record.rows[(home, credential_id)] = VaultRow(
        home=row.home, credential_id=row.credential_id, metadata=row.metadata, expires_at=row.expires_at,
        encrypted_data=VaultEncryption("another-master-key").encrypt_credential(
            {"token": "t"}, row_binding(row.home, row.credential_id, row.metadata)),
    )
    redis._data.clear()


def test_a_vault_row_that_does_not_decrypt_raises_and_an_absent_one_is_not_found(
    monkeypatch: pytest.MonkeyPatch, _memory_vault_record: Any
) -> None:
    from tests.fixtures.memory_vault import memory_vault

    from motet.core.security.vault_service import CredentialAccessRequest

    vault, redis = memory_vault(monkeypatch)
    _store_then_reseal_under_another_master_key(vault, _memory_vault_record, redis, "zoom_oauth")
    request = CredentialAccessRequest(principal_id="alice", tenant_id="acme", credential_key="zoom_oauth")

    with capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
        vault.retrieve_credential(request)
    assert raised.value.store == "vault" and raised.value.key == "acme/zoom_oauth"
    _unreadable_logged(logs, "vault")

    missing = vault.retrieve_credential(CredentialAccessRequest(principal_id="alice", tenant_id="acme",
                                                                credential_key="never_stored"))
    assert missing.success is False and missing.error_message.startswith("Credential not found")


def test_the_resolve_client_raises_on_a_record_unreadable_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from motet.core.security.seat_vault_client import HttpVaultClient

    client = HttpVaultClient(resolve_url="http://api/api/v1/vault/resolve", auth_token="dt_token")
    answer = httpx.Response(500, json={"detail": "Stored data could not be read.", "code": "record_unreadable"})
    with pytest.raises(RecordUnreadable):
        client._resolve_uncached(lambda *_a, **_k: answer, "zoom_oauth", None, None)
    with pytest.raises(RecordUnreadable):
        client._resolve_checked(lambda *_a, **_k: answer, "zoom_oauth", None)
    other = httpx.Response(500, json={"detail": "boom", "code": "internal_error"})
    assert client._resolve_checked(lambda *_a, **_k: other, "zoom_oauth", None) == (None, "HTTP 500 from the vault")


class _GrantVault:
    """A vault whose grant-key row answers as ``answer`` says."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.stores: list = []

    def retrieve_credential(self, request: Any) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def store_credential(self, **kwargs: Any) -> bool:
        self.stores.append(kwargs)
        return True


@pytest.mark.parametrize("answer", [
    RecordUnreadable("vault", "platform/grant", None, "RuntimeError: Credential decryption failed"),
    SimpleNamespace(success=False, credential_data=None, error_message="Internal error: Valkey is down"),
])
def test_the_grant_signing_key_is_never_minted_over_a_row_that_did_not_read(
    monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    from motet.core.security import user_grant_keys as keys

    keys.reset_grant_key_cache()
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    vault = _GrantVault(answer)
    with pytest.raises(Exception) as raised:
        keys.grant_key_ring(vault=vault, create=True)
    assert isinstance(raised.value, RecordUnreadable) or getattr(raised.value, "reason", "") == "key_read_failed"
    assert vault.stores == []
    keys.reset_grant_key_cache()


# --- API rendering ---


def test_an_uncaught_unreadable_record_is_a_500_without_its_detail() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.interfaces.api.shared.errors import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)

    @app.get("/boom")
    def _boom() -> None:
        raise RecordUnreadable("memory", "acme:mem:default:m1", "acme", "EncryptionError: wrong key or AAD")

    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert response.status_code == 500
    assert response.json()["code"] == "record_unreadable"
    assert "m1" not in json.dumps(response.json())


def test_the_payload_context_names_the_store() -> None:
    from motet.core.security.encrypted_payload_store import _store_name

    assert _store_name(EncryptionContext.TOOL_ARTIFACT.value) == "artifact"
    assert _store_name(EncryptionContext.MEMORY.value) == EncryptionContext.MEMORY.value


# --- an outage is not unreadable data ---


class _KekOutage(DummyEncryptionService):
    """A key service whose KEK fetch fails, as when the vault's Valkey cannot be reached."""

    def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
        raise EncryptionError("Tenant KEK vault row exists but could not be retrieved for acme")


def test_a_kek_outage_propagates_as_itself_never_as_an_unreadable_record() -> None:
    from motet.core.memory.redis_store import RedisStore
    from motet.core.types import MemoryItem

    redis = MemoryRedis()
    RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=SERVICE).upsert(
        MemoryItem(id="m1", type="note", content="x", tenant_id="acme", project_id="default"))
    down = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=_KekOutage())
    with capture_logs() as logs, pytest.raises(EncryptionError) as raised:
        down.get("m1")
    assert not isinstance(raised.value, RecordUnreadable) and "could not be retrieved" in str(raised.value)
    assert not [e for e in logs if e["event"] == "stored_record_unreadable"]


def test_a_dek_its_named_kek_does_not_open_is_a_sealed_data_mismatch() -> None:
    from motet.core.security.encryption_service import EncryptionService, SealedDataMismatch

    service = object.__new__(EncryptionService)
    service._unwrap_kek = lambda tenant_id, fpr: b"\x01" * 32
    blob = {"tenant_id": "acme", "encryption_version": "aes-256-gcm-v1", "kek_fingerprint_sha256": "f" * 64,
            "wrapped_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "iv": "AAAAAAAAAAAAAAAA"}
    with pytest.raises(SealedDataMismatch, match="does not open the DEK"):
        service.unwrap_key(blob)
    with pytest.raises(SealedDataMismatch, match="does not open the DEK"):  # a malformed IV is the record's too
        service.unwrap_key({**blob, "iv": "AAAA"})


def test_a_wrap_that_names_no_key_or_one_no_version_has_is_a_sealed_data_mismatch() -> None:
    from motet.core.security.encryption_service import EncryptionService, SealedDataMismatch
    from motet.core.security.tenant_key_versions import KeyRow

    service = object.__new__(EncryptionService)
    reads: list = []
    service.tenant_key_row = lambda tenant_id, fresh=False: reads.append(fresh) or KeyRow(key=b"\x01" * 32)
    blob = {"tenant_id": "acme", "encryption_version": "aes-256-gcm-v1",
            "wrapped_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "iv": "AAAAAAAAAAAAAAAA"}
    with pytest.raises(SealedDataMismatch, match="Missing kek_fingerprint_sha256"):
        service.unwrap_key(blob)
    with pytest.raises(SealedDataMismatch, match="no version of tenant acme's key has"):
        service.unwrap_key({**blob, "kek_fingerprint_sha256": "f" * 64})
    assert reads == [False, True]  # the row is read again once before the record is blamed


class _VaultServiceThatCannotOpen:
    def __init__(self) -> None:
        self.calls = 0

    def retrieve_credential(self, request: Any) -> Any:
        self.calls += 1
        raise RecordUnreadable("vault", "acme:github_token", "acme", "EncryptionError: wrong key or AAD")


def test_vault_get_credential_raises_on_an_unreadable_row_never_answers_absent() -> None:
    from motet.core.security.vault_client import VaultClient, VaultClientConfig

    service = _VaultServiceThatCannotOpen()
    client = VaultClient(VaultClientConfig(enable_caching=False, retry_delay_seconds=0), vault_service=service)
    context = SimpleNamespace(principal_id="p1", tenant_id="acme", project_id="default")
    with pytest.raises(RecordUnreadable):
        client.get_credential("github_token", context)
    with pytest.raises(RecordUnreadable):
        client.read_as_runtime("github_token", tenant_id="acme")
    assert service.calls == 2  # no retries for a row that does not open


def test_s3_get_metadata_raises_on_an_unreadable_row_like_the_redis_store(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore

    store = S3ArtifactStore.__new__(S3ArtifactStore)

    def unreadable(*_a: Any, **_k: Any) -> Any:
        raise RecordUnreadable("artifact", "acme:artifact:meta:a1", "acme", "EncryptionError: wrong key or AAD")

    monkeypatch.setattr(store, "_load_or_recover_metadata", unreadable)
    with pytest.raises(RecordUnreadable):
        store.get_metadata("a1", tenant_id="acme")

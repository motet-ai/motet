"""
Motet - Stored-data migration 0001 (project label) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    Unit tests for ``motet.core.data_migrations.m0001_project_label``.
    Records are written the way a stack wrote them before the project
    rename (sealed under the AAD that names ``motet_id``, the field stored
    as ``motet_id``), shown to be unreadable to the current code (the store
    raises ``RecordUnreadable``), then resealed: a published bundle package
    fetches again, a memory item and a tool invocation read again (the
    invocation's metadata renamed), an old project-scope bundle-state value
    moves to the project scope and opens there, and an install's
    ``targeting.motet_ids`` becomes ``project_ids`` and routes as a global
    install. Records stored in clear are renamed: conversation owners
    (logged), memory vector and chunk documents, and vault metadata
    (ciphertext kept, copies invalidated). Task response stream entries
    from before the rename are deleted (a stream with newer entries keeps
    those). A dry run writes nothing; a second run (``run`` included)
    finds every record current. A record that opens to bytes that are not
    UTF-8 JSON is reported unreadable and left, in a dry run and an apply.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.unit.core.artifacts.test_s3_artifact_store: S3 client, config and key-wrapping doubles
    - motet.core.data_migrations.m0001_project_label: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0001_project_label.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import pytest

from motet.core.data_migrations import m0001_project_label as reseal
from motet.core.data_migrations.base import MigrationContext
from motet.core.distributed.tenant_keys import stable_aad_logical_key
from motet.core.records.change_log import stream_key
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.security.envelope_helper import envelope_encrypt_bytes
from motet.core.security.json_helpers import json_dumps_compact
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService, DummyS3Config, FakeS3Client

SERVICE = DummyEncryptionService()


def _old_seal(key: str, payload: bytes, *, context: str, tenant: str, principal: Optional[str] = None,
              project: Optional[str] = None, plaintext_fields: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """A mapping as the encrypted payload store sealed it before the rename."""
    aad = reseal.old_payload_store_aad(key=stable_aad_logical_key(key, tenant), payload_context=context,
                                       tenant_id=tenant, project=project or "", principal=principal or "")
    sealed = envelope_encrypt_bytes(payload_bytes=payload, tenant_id=tenant, encryption_service=SERVICE,
                                    context=EncryptionContext.ENCRYPTED_PAYLOAD_STORE.value, aad=aad)
    mapping = {"_envelope": json_dumps_compact(sealed.envelope), "tenant_id": tenant}
    if principal:
        mapping["principal_id"] = principal
    if project:
        mapping["motet_id"] = project
    for k, v in (plaintext_fields or {}).items():
        mapping[k] = json_dumps_compact(v) if isinstance(v, (dict, list)) else str(v)
    return mapping


def _relabel(record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` with ``project_id`` named as the old code named it."""
    out = dict(record)
    out["motet_id"] = out.pop("project_id")
    return out


def test_old_aad_is_the_pre_rename_aad() -> None:
    """Golden digests from the pre-rename aad_helpers (51f74fda3)."""
    kw = dict(key="artifacts/tenant/acme/a1.json", payload_context="tool_artifact", tenant_id="acme",
              principal="service:acme")
    assert reseal.old_payload_store_aad(project="", **kw).hex() == (
        "43b8b392d2fc1eeda0fa935b43a85bdd6cc26546d8b27ef009337eb81eaa0145"
    )
    assert reseal.old_payload_store_aad(project="default", **kw).hex() == (
        "b8f427a345c0cc57e73ff00c93274b86defe32d3cda0e7be9da8aebac963e571"
    )


# --- S3 artifacts: a bundle package ---


def _s3_store(redis: MemoryRedis, s3: FakeS3Client) -> Any:
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore

    return S3ArtifactStore(service_name="reseal_test", s3_client=s3, redis_client=redis, config=DummyS3Config(),
                           encryption_service=SERVICE)


def _age_s3_artifact(store: Any, tenant: str, artifact_id: str) -> None:
    """Rewrite an artifact as the pre-rename store wrote it: old AAD, ``motet_id`` in wrapper, sidecar and hash."""
    meta = store._load_metadata(artifact_id, tenant)
    object_key = meta["object_key"]
    mapping = json.loads(store._transport.get(object_key))
    wrapper = json.loads(store._encryption.process_get(
        key=object_key, data=mapping, isolation=reseal.IsolationContext(tenant_id=tenant),
        context=EncryptionContext.TOOL_ARTIFACT.value,
    ).plaintext)
    rest = {k: v for k, v in mapping.items() if k not in ("_envelope", "tenant_id", "principal_id", "project_id")}
    old = _old_seal(object_key, json.dumps(_relabel(wrapper), separators=(",", ":")).encode(),
                    context=EncryptionContext.TOOL_ARTIFACT.value, tenant=tenant,
                    principal=mapping.get("principal_id"), project=mapping.get("project_id"), plaintext_fields=rest)
    store._put_object(object_key, json.dumps(old).encode(), content_type="application/json")
    store._store_metadata_sidecar(_relabel(meta))
    meta_key = store._meta_key(artifact_id, tenant)
    store._redis.hdel(meta_key, "project_id")
    store._redis.hset(meta_key, mapping={"motet_id": meta["project_id"]})


def test_a_package_sealed_before_the_rename_fetches_again_after_the_reseal() -> None:
    from motet.core.bundles import bundle_registry as registry

    redis, s3 = MemoryRedis(), FakeS3Client()
    store = _s3_store(redis, s3)
    package = b"hosted-demo package bytes"
    record = registry.publish_package(redis, owner="acme", name="hosted-demo", bundle_version="v1",
                                      artifact_bytes=package, store=store)
    _age_s3_artifact(store, "acme", record.artifact_id)
    with pytest.raises(RecordUnreadable):
        registry.fetch_package_bytes(redis, "acme", "hosted-demo", "v1", store=store)

    dry = reseal.reseal_s3_artifacts(store, "acme", reseal.Resealer(SERVICE), apply=False)
    assert [r["status"] for r in dry] == ["would_reseal"]
    with pytest.raises(RecordUnreadable):
        registry.fetch_package_bytes(redis, "acme", "hosted-demo", "v1", store=store)

    applied = reseal.reseal_s3_artifacts(store, "acme", reseal.Resealer(SERVICE), apply=True)
    assert [r["status"] for r in applied] == ["resealed"]
    assert registry.fetch_package_bytes(redis, "acme", "hosted-demo", "v1", store=store) == package
    meta = store._load_metadata(record.artifact_id, "acme")
    sidecar = store._read_metadata_sidecar(store._metadata_object_key(meta["object_key"]))
    assert "motet_id" not in meta and "project_id" in meta
    assert "motet_id" not in sidecar and "project_id" in sidecar
    assert "motet_id" not in json.loads(store._transport.get(meta["object_key"]))

    again = reseal.reseal_s3_artifacts(store, "acme", reseal.Resealer(SERVICE), apply=True)
    assert [r["status"] for r in again] == ["current"]


def test_an_artifact_that_opens_under_neither_aad_is_reported_and_left() -> None:
    redis, s3 = MemoryRedis(), FakeS3Client()
    store = _s3_store(redis, s3)
    artifact_id = store.put(payload=b"x", content_type="application/octet-stream", tenant_id="acme",
                            principal_id="service:acme")
    object_key = store._load_metadata(artifact_id, "acme")["object_key"]
    # Sealed for another key: neither AAD at this key opens it.
    mapping = _old_seal("artifacts/tenant/acme/other.json", b"{}", context=EncryptionContext.TOOL_ARTIFACT.value,
                        tenant="acme")
    store._put_object(object_key, json.dumps(mapping).encode(), content_type="application/json")

    reports = reseal.reseal_s3_artifacts(store, "acme", reseal.Resealer(SERVICE), apply=True)
    assert [r["status"] for r in reports] == ["unreadable"]
    assert json.loads(store._transport.get(object_key)) == mapping


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_a_valkey_artifact_that_opens_to_bytes_that_are_not_utf8_json_is_reported_and_left(apply: bool) -> None:
    redis = MemoryRedis()
    key = "acme:art:a1"
    mapping = _old_seal(key, b'{"name": "caf\xe9"}', context=EncryptionContext.TOOL_ARTIFACT.value, tenant="acme",
                        project="default")
    redis.hset(key, mapping=mapping)

    report = reseal.reseal_valkey_artifact(redis, key, reseal.Resealer(SERVICE), apply=apply)
    assert report["status"] == "unreadable" and "UnicodeDecodeError" in report["reason"]
    assert redis.hgetall(key) == mapping


# --- memory items ---


def test_a_memory_item_sealed_before_the_rename_reads_again() -> None:
    from motet.core.memory.redis_store import RedisStore
    from motet.core.types import MemoryItem

    redis = MemoryRedis()
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=SERVICE)
    item = MemoryItem(id="mem-1", type="note", content="remembered", tenant_id="acme", project_id="default",
                      principal_id="acme-user", conversation_id="conv-1", created_at=datetime.now(timezone.utc))
    store.upsert(item)
    key = store._key("mem-1")
    redis.delete(key)
    redis.hset(key, mapping=_old_seal(
        key, json.dumps({"schema_version": "redis-memory-envelope-v1",
                         "memory": _relabel(item.model_dump(mode="json"))}).encode(),
        context=EncryptionContext.MEMORY.value, tenant="acme", principal="acme-user", project="default",
    ))
    with pytest.raises(RecordUnreadable):
        store.get("mem-1")

    logged = len(redis.xrange(stream_key("acme")))
    reports = reseal.reseal_valkey(redis, reseal.Resealer(SERVICE), SERVICE, apply=True)
    assert [(r["key"], r["status"]) for r in reports] == [(key, "resealed")]
    found = store.get("mem-1")
    assert found is not None and found.content == "remembered" and found.project_id == "default"
    assert "motet_id" not in redis.hgetall(key)
    assert len(redis.xrange(stream_key("acme"))) == logged + 1
    assert reseal.reseal_valkey(redis, reseal.Resealer(SERVICE), SERVICE, apply=True)[0]["status"] == "current"


# --- bundle state ---


def test_an_old_project_scope_state_value_moves_to_the_project_scope() -> None:
    from motet.core.security.encrypted_payload_store import IsolationContext, SyncEncryptedPayloadStore

    redis = MemoryRedis()
    old_key = "acme:bundle_state:hosted-demo:m:default:counter"
    old_index = "acme:bundle_state:hosted-demo:i:m:default"
    redis.set(old_key, json.dumps(_old_seal(old_key, b"{\"n\":3}", context=EncryptionContext.BUNDLE_STATE.value,
                                            tenant="acme")), ex=600)
    redis.sadd(old_index, "counter")

    reports = reseal.reseal_bundle_state(redis, reseal.Resealer(SERVICE), apply=True)
    assert sorted(r["status"] for r in reports) == ["moved", "moved"]
    new_key = "acme:bundle_state:hosted-demo:p:default:counter"
    assert redis.get(old_key) is None and not redis.smembers(old_index)
    assert redis.smembers("acme:bundle_state:hosted-demo:i:p:default") == {"counter"}
    assert 0 < redis.ttl(new_key) <= 600
    opened = SyncEncryptedPayloadStore("bundle_state", redis_client=redis, encryption_service=SERVICE).decrypt_json(
        key=new_key, data=json.loads(redis.get(new_key)), isolation=IsolationContext(tenant_id="acme"),
        context=EncryptionContext.BUNDLE_STATE.value,
    )
    assert opened == {"n": 3}
    assert reseal.reseal_bundle_state(redis, reseal.Resealer(SERVICE), apply=True) == [
        {"store": "bundle_state", "key": new_key, "status": "current"}
    ]


# --- bundle installs ---


def test_an_install_with_motet_ids_targeting_routes_as_a_global_install_after_the_rename() -> None:
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    redis = MemoryRedis()
    registry.write_install(redis, "acme", registry.InstallRecord(
        name="hosted-demo", bundle_version="v1", publisher="acme",
        targeting={"motet_ids": [], "worker_ids": [], "worker_tags": []},
    ))
    assert [r["status"] for r in reseal.rename_install_targeting(redis, ["acme"], apply=False)] == ["would_rename"]
    assert "motet_ids" in registry.get_install(redis, "acme", "hosted-demo").targeting

    assert [r["status"] for r in reseal.rename_install_targeting(redis, ["acme"], apply=True)] == ["renamed"]
    install = registry.get_install(redis, "acme", "hosted-demo")
    assert install.targeting == {"project_ids": [], "worker_ids": [], "worker_tags": []}
    assert views.entry_targeting(["acme"], install) == {
        "project_ids": [], "worker_ids": [], "worker_tags": [], "tenant_ids": ["acme"],
    }
    assert len(registry.history(redis, "acme", "hosted-demo")) == 1
    assert reseal.rename_install_targeting(redis, ["acme"], apply=True) == []


@pytest.mark.parametrize("mapped, expected", [
    # A tenant seeded in the catalog whose Valkey is not provisioned yet has no installs to read.
    ({"acme"}, ["acme", "platform"]),
    # A test instance holds every tenant.
    (None, ["acme", "operator", "platform"]),
])
def test_install_owners_leave_out_a_tenant_without_a_valkey(monkeypatch, mapped, expected) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.tenancy.tenant_registry.TenantRegistry",
                        lambda: SimpleNamespace(list_tenants=lambda: [SimpleNamespace(id="acme"),
                                                                     SimpleNamespace(id="operator")]))
    monkeypatch.setattr("motet.core.bundles.bundle_registry.publishers", lambda redis: ["platform"])
    monkeypatch.setattr("motet.core.distributed.plane_router.tenants_with_valkeys", lambda: mapped)
    assert reseal.install_owners(object()) == expected


@pytest.mark.parametrize("record, renamed", [({"motet_id": "x"}, True), ({"project_id": "x"}, False)])
def test_rename_label(record: Dict[str, Any], renamed: bool) -> None:
    assert reseal.rename_label(record) is renamed
    assert record == {"project_id": "x"}


# --- tool invocations (memory items with a longer id and the field in metadata) ---


def _tool_invocation(**metadata: Any) -> Any:
    from motet.core.types import MemoryItem

    return MemoryItem(id="tool_invocation:conv-1:call-1", type="tool_invocation", content="ran a tool",
                      tenant_id="acme", project_id="default", principal_id="acme-user", conversation_id="conv-1",
                      metadata={"tool_name": "core.current_time", **metadata},
                      created_at=datetime.now(timezone.utc))


def test_a_tool_invocation_sealed_before_the_rename_reads_again_with_its_metadata_renamed() -> None:
    from motet.core.memory.redis_store import RedisStore

    redis = MemoryRedis()
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=SERVICE)
    item = _tool_invocation()
    store.upsert(item)
    key = store._key(item.id)
    old = _relabel(item.model_dump(mode="json"))
    old["metadata"]["motet_id"] = "default"
    redis.delete(key)
    redis.hset(key, mapping=_old_seal(
        key, json.dumps({"schema_version": "redis-memory-envelope-v1", "memory": old}).encode(),
        context=EncryptionContext.MEMORY.value, tenant="acme", principal="acme-user", project="default",
    ))
    with pytest.raises(RecordUnreadable):
        store.get(item.id)

    reports = reseal.reseal_valkey(redis, reseal.Resealer(SERVICE), SERVICE, apply=True)
    assert [(r["key"], r["status"]) for r in reports] == [(key, "resealed")]
    found = store.get(item.id)
    assert found is not None and found.metadata == {"tool_name": "core.current_time", "project_id": "default"}


def test_a_current_item_whose_metadata_holds_the_old_field_is_renamed() -> None:
    from motet.core.memory.redis_store import RedisStore

    redis = MemoryRedis()
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=SERVICE)
    store.upsert(_tool_invocation(motet_id="default"))

    assert [r["status"] for r in reseal.reseal_valkey(redis, reseal.Resealer(SERVICE), SERVICE, apply=True)] == [
        "renamed"
    ]
    assert store.get("tool_invocation:conv-1:call-1").metadata == {"tool_name": "core.current_time",
                                                                  "project_id": "default"}
    assert reseal.reseal_valkey(redis, reseal.Resealer(SERVICE), SERVICE, apply=True)[0]["status"] == "current"


# --- conversation owners ---


def test_a_conversation_owner_is_renamed_and_logged() -> None:
    redis = MemoryRedis()
    key = "acme:conv:owner:default:conv-1"
    redis.set(key, json.dumps({"principal_id": "u1", "motet_id": "default", "tenant_id": "acme",
                               "conversation_id": "conv-1"}))
    redis.set("acme:conv:owner:default:conv-2", json.dumps({"principal_id": "u1", "project_id": "default"}))

    assert [r["status"] for r in reseal.rename_conversation_owners(redis, apply=False)] == ["would_rename"]
    assert "motet_id" in json.loads(redis.get(key))
    assert [r["key"] for r in reseal.rename_conversation_owners(redis, apply=True)] == [key]
    assert json.loads(redis.get(key)) == {"principal_id": "u1", "tenant_id": "acme", "conversation_id": "conv-1",
                                          "project_id": "default"}
    logged = [fields for _, fields in redis.xrange(stream_key("acme"))]
    assert [(f["family"], f["key"]) for f in logged] == [("conversation", "conv:owner:default:conv-1")]
    assert reseal.rename_conversation_owners(redis, apply=True) == []


# --- search indexes ---


def _attribute(name: str, kind: str = "TAG") -> list:
    if kind == "VECTOR":
        return ["identifier", name, "attribute", name, "type", "VECTOR",
                "index", ["capacity", 10240, "dimensions", 384, "distance_metric", "COSINE"]]
    return ["identifier", name, "attribute", name, "type", kind, "SEPARATOR", ","]


class SearchRedis(MemoryRedis):
    """MemoryRedis plus the FT._LIST / FT.INFO / FT.DROPINDEX replies the migration reads."""

    def __init__(self, indexes: Dict[str, Dict[str, Any]]) -> None:
        super().__init__()
        self.indexes = indexes
        self.dropped: list = []

    def execute_command(self, *args: Any) -> Any:
        if args[0] == "FT._LIST":
            return list(self.indexes)
        if args[0] == "FT.INFO":
            spec = self.indexes[args[1]]
            return ["index_name", args[1], "index_definition", ["key_type", "HASH", "prefixes", [spec["prefix"]]],
                    "attributes", [_attribute(a) for a in spec["fields"]] + [_attribute("embedding", "VECTOR")]]
        if args[0] == "FT.DROPINDEX":
            self.dropped.append(args[1])
            self.indexes.pop(args[1])
            return "OK"
        raise AttributeError(args[0])


def test_documents_with_the_old_field_are_renamed_and_the_index_left_to_the_schema_check() -> None:
    redis = SearchRedis({
        "imf_memory_vectors_idx:acme": {"prefix": "acme:memvec:", "fields": ["memory_id", "motet_id"]},
        "artifact_chunks:acme": {"prefix": "acme:artifact_chunk:acme:", "fields": ["chunk_id", "motet_id"]},
        "imf_memory_vectors_idx:globex": {"prefix": "globex:memvec:", "fields": ["memory_id", "project_id"]},
    })
    redis.hset("acme:memvec:m1", mapping={"memory_id": "m1", "motet_id": "default", "embedding": "\x00\x01"})
    redis.hset("acme:artifact_chunk:acme:a1:s:0", mapping={"chunk_id": "c1", "motet_id": "default"})
    redis.hset("globex:memvec:m2", mapping={"memory_id": "m2", "project_id": "default"})

    kw = dict(memory_base="imf_memory_vectors_idx", chunk_base="artifact_chunks")
    dry = reseal.rename_search_documents(redis, apply=False, **kw)
    assert sorted((r["key"], r["status"], r["documents"]) for r in dry) == [
        ("artifact_chunks:acme", "would_rename", 1), ("imf_memory_vectors_idx:acme", "would_rename", 1),
    ]
    assert redis.hexists("acme:memvec:m1", "motet_id")

    reseal.rename_search_documents(redis, apply=True, **kw)
    assert redis.dropped == []
    assert redis.hgetall("acme:memvec:m1") == {"memory_id": "m1", "project_id": "default", "embedding": "\x00\x01"}
    assert redis.hgetall("acme:artifact_chunk:acme:a1:s:0") == {"chunk_id": "c1", "project_id": "default"}
    logged = [fields for _, fields in redis.xrange(stream_key("acme"))]
    assert [(f["family"], f["key"]) for f in logged] == [("vector", "memvec:m1")]
    assert reseal.rename_search_documents(redis, apply=True, **kw) == []


# --- vault ---


class MemoryVaultRecord:
    def __init__(self) -> None:
        self.rows: Dict[tuple, Any] = {}

    def list_ids(self, homes: Any = None) -> list:
        return sorted(self.rows)

    def get(self, home: str, credential_id: str) -> Any:
        return self.rows.get((home, credential_id))

    def put(self, row: Any, *, if_absent: bool = False) -> bool:
        self.rows[(row.home, row.credential_id)] = row
        return True


def test_vault_metadata_uses_the_project_names_and_the_ciphertext_is_kept() -> None:
    from motet.core.security.vault_record import VaultRow

    record = MemoryVaultRecord()
    record.put(VaultRow(home="acme", credential_id="github", encrypted_data="ciphertext-1",
                        metadata={"scope": "motet", "motet_id": "default_motet", "tenant_id": "acme"}))
    record.put(VaultRow(home="acme", credential_id="encryption:tenant:acme", encrypted_data="kek",
                        metadata={"scope": "global", "motet_id": "None"}))
    record.put(VaultRow(home="acme", credential_id="current", encrypted_data="c",
                        metadata={"scope": "project", "project_id": "default"}))
    invalidated: list = []

    def _invalidate(home: str, credential_id: str) -> None:
        invalidated.append((home, credential_id))

    assert len(reseal.rename_vault_rows(record, apply=False, invalidate=_invalidate)) == 2
    assert invalidated == [] and "motet_id" in record.get("acme", "github").metadata

    reports = reseal.rename_vault_rows(record, apply=True, invalidate=_invalidate)
    assert sorted(r["key"] for r in reports) == ["acme/encryption:tenant:acme", "acme/github"]
    assert sorted(invalidated) == [("acme", "encryption:tenant:acme"), ("acme", "github")]
    github = record.get("acme", "github")
    assert github.metadata == {"scope": "project", "project_id": "default", "tenant_id": "acme"}
    assert github.encrypted_data == "ciphertext-1"
    assert record.get("acme", "encryption:tenant:acme").metadata == {"scope": "global", "project_id": "None"}
    assert record.get("acme", "encryption:tenant:acme").encrypted_data == "kek"
    assert reseal.rename_vault_rows(record, apply=True, invalidate=_invalidate) == []


# --- task response streams ---


def test_task_response_streams_written_before_the_rename_are_deleted() -> None:
    redis = MemoryRedis()
    old, new, mixed = ("acme:task:t-old:response", "acme:task:t-new:response", "acme:task:t-mixed:response")
    redis.xadd(old, {"event": "start", "motet_id": "default", "_envelope": "{}"})
    redis.xadd(old, {"event": "end", "motet_id": "default", "_envelope": "{}"})
    redis.xadd(new, {"event": "start", "project_id": "default", "_envelope": "{}"})
    redis.xadd(mixed, {"event": "start", "motet_id": "default", "_envelope": "{}"})
    redis.xadd(mixed, {"event": "end", "project_id": "default", "_envelope": "{}"})

    dry = {r["key"]: r["status"] for r in reseal.delete_old_task_streams(redis, apply=False)}
    assert dry == {old: "would_delete", mixed: "would_trim"}
    assert redis.xlen(old) == 2
    reseal.delete_old_task_streams(redis, apply=True)
    assert redis.xlen(old) == 0 and redis.xlen(new) == 1
    assert [fields["event"] for _, fields in redis.xrange(mixed)] == ["end"]
    assert reseal.delete_old_task_streams(redis, apply=True) == []


# --- the whole migration ---


def test_the_migration_runs_every_store_and_a_second_run_finds_everything_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.bundles import bundle_registry as registry

    monkeypatch.setattr("motet.core.data_migrations.search_index_schema.index_bases",
                        lambda: ("imf_memory_vectors_idx", "artifact_chunks"))
    redis = SearchRedis({})
    s3 = FakeS3Client()
    store = _s3_store(redis, s3)
    record = registry.publish_package(redis, owner="acme", name="hosted-demo", bundle_version="v1",
                                      artifact_bytes=b"pkg", store=store)
    _age_s3_artifact(store, "acme", record.artifact_id)
    redis.set("acme:conv:owner:default:conv-1", json.dumps({"principal_id": "u1", "motet_id": "default"}))
    vault = MemoryVaultRecord()
    ctx = MigrationContext(redis=redis, encryption_service=SERVICE, artifact_store=store, vault_record=vault,
                           tenants=["acme"])

    first = reseal.run(ctx, True)
    assert sorted((r["store"], r["status"]) for r in first if r["status"] != "current") == [
        ("conversation_owner", "renamed"), ("s3_artifact", "resealed"),
    ]
    assert registry.fetch_package_bytes(redis, "acme", "hosted-demo", "v1", store=store) == b"pkg"
    assert {r["status"] for r in reseal.run(ctx, True)} == {"current"}
    assert reseal.MIGRATION.id == "0001_project_label"


def test_a_kek_outage_fails_the_sweep_instead_of_reporting_records_unreadable() -> None:
    from motet.core.memory.redis_store import RedisStore
    from motet.core.security.encryption_service import EncryptionError
    from motet.core.types import MemoryItem

    class _KekOutage(DummyEncryptionService):
        def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
            raise EncryptionError("Tenant KEK vault row exists but could not be retrieved for acme")

    redis = MemoryRedis()
    RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=SERVICE).upsert(
        MemoryItem(id="m1", type="note", content="x", tenant_id="acme", project_id="default"))
    outage = _KekOutage()
    with pytest.raises(EncryptionError, match="could not be retrieved"):
        reseal.reseal_valkey(redis, reseal.Resealer(outage), outage, apply=False)


def test_bundle_state_stored_before_it_was_sealed_is_reported_unreadable_and_left() -> None:
    redis = MemoryRedis()
    redis.set("acme:bundle_state:perm-probe:m:default:probe", "1")
    redis.set("acme:bundle_state:hosted-demo:m:default:bench", json.dumps({"n": 1}))

    reports = reseal.reseal_bundle_state(redis, reseal.Resealer(SERVICE), apply=True)
    assert sorted((r["key"], r["status"]) for r in reports) == [
        ("acme:bundle_state:hosted-demo:m:default:bench", "unreadable"),
        ("acme:bundle_state:perm-probe:m:default:probe", "unreadable"),
    ]
    assert all("not a sealed record" in r["reason"] for r in reports)
    assert redis.get("acme:bundle_state:perm-probe:m:default:probe") == "1"


def test_documents_are_read_through_the_binary_client() -> None:
    from types import SimpleNamespace

    class TextOnly(SearchRedis):
        """A decoding client: a hash with raw embedding bytes cannot be read whole."""

        def hgetall(self, key: Any) -> Any:
            raise UnicodeDecodeError("utf-8", b"\xd7", 0, 1, "invalid continuation byte")

    redis = TextOnly({"imf_memory_vectors_idx:acme": {"prefix": "acme:memvec:", "fields": ["motet_id"]}})
    redis.hset("acme:memvec:m1", mapping={"memory_id": "m1", "motet_id": "default"})
    binary = SimpleNamespace(hgetall=lambda key: SearchRedis.hgetall(redis, key), pipeline=redis.pipeline)

    with pytest.raises(UnicodeDecodeError):
        reseal.rename_search_documents(redis, apply=True, memory_base="imf_memory_vectors_idx",
                                       chunk_base="artifact_chunks")
    reports = reseal.rename_search_documents(redis, apply=True, memory_base="imf_memory_vectors_idx",
                                             chunk_base="artifact_chunks", binary=binary)
    assert [r["status"] for r in reports] == ["renamed"]
    assert SearchRedis.hgetall(redis, "acme:memvec:m1") == {"memory_id": "m1", "project_id": "default"}

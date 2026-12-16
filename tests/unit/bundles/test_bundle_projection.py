"""
Motet - Bundle registry projection unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The bundle registries are written to the record and projected into
    Valkey: a flushed Valkey is rebuilt key for key by the reconcile, which
    moves the owner's generation; a write deletes registry keys the record
    no longer holds and leaves the working state (generation, reports,
    shared generation) alone; Valkey keeps the newest 50 history entries
    while the record keeps all; a write that raises changes neither the
    record nor Valkey, and its after-commit work does not run.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.memory_catalog.MemoryBundleRecord
    - motet.core.bundles: bundle_registry, bundle_projection

Usage:
    pytest tests/unit/bundles/test_bundle_projection.py -q
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.bundle_projection import reconcile_bundle_projection, revision_key
from tests.fixtures.memory_redis import MemoryRedis


class _Store:
    """An artifact store that keeps bytes in a dict."""

    def __init__(self) -> None:
        self.blobs: Dict[str, bytes] = {}

    def put(self, data: bytes, **_kw: Any) -> str:
        key = f"art-{len(self.blobs)}"
        self.blobs[key] = bytes(data)
        return key

    def get(self, artifact_id: str, **_kw: Any) -> Any:
        return self.blobs.get(artifact_id)

    def delete(self, artifact_id: str, **_kw: Any) -> None:
        self.blobs.pop(artifact_id, None)


@pytest.fixture()
def redis() -> MemoryRedis:
    return MemoryRedis()


@pytest.fixture()
def store() -> _Store:
    return _Store()


def _dump(redis: MemoryRedis) -> Dict[str, Any]:
    return {key: copy.deepcopy(value) for key, value in redis._data.items()}


def _seed(redis: MemoryRedis, store: _Store) -> None:
    registry.publish_package(redis, owner="platform", name="sales", bundle_version="v1", artifact_bytes=b"one",
                             store=store, catalog={"commands": ["sales.quote"]})
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1",
                             store=store, installed_by="ops")
    registry.decline(redis, "acme", "crm")
    registry.claim_source(redis, "platform", "sales", "git:repo@main")
    registry.put_image(redis, "platform", "ck1", {"worker_image_ref": "img@sha256:1"})


def test_a_flushed_valkey_is_rebuilt_and_the_generation_moves(redis, store, memory_bundle_record) -> None:
    _seed(redis, store)
    before = _dump(redis)
    registry.bump_generation(redis, "acme")
    redis.flushdb()

    report = reconcile_bundle_projection(redis, memory_bundle_record)

    assert report["after_flush"] is True and set(report["rebuilt"]) == {"acme", "platform"}
    after = _dump(redis)
    rebuilt = {k: v for k, v in after.items() if not k.endswith((":gen", ":catalog:projected:bundle", ":bundle_names"))}
    assert rebuilt == before
    # The full pass writes each owner's name index, which the seats read.
    assert after["acme:bundle_names"] == {"sales.quote": "sales"}
    assert registry.generation(redis, "acme") == "1"  # the flush lost it; the rebuild moved it
    assert registry.get_install(redis, "acme", "sales").bundle_version == "v1"
    assert reconcile_bundle_projection(redis, memory_bundle_record) == {"status": "skipped"}


def test_a_write_deletes_what_the_record_dropped_and_keeps_working_state(redis, store) -> None:
    leftover = registry.registry_key("acme", "worker_state:sales")  # a key no projection wrote
    redis.hset(leftover, mapping={"w": "1"})
    _seed(redis, store)
    assert not redis.exists(leftover)  # the first projection, with no manifest yet, scans the owner's prefix

    registry.write_report(redis, "acme", "w1", {"generation": "3"})
    registry.bump_generation(redis, "acme")
    registry.mark_shared_seen(redis, "acme", "7")
    package = registry.package_key("acme", "sales", "v1")
    assert redis.exists(package)

    registry.remove_install(redis, "acme", "sales", store=store)

    assert not redis.exists(package) and not redis.exists(registry.install_key("acme", "sales"))
    assert registry.get_report(redis, "acme", "w1") == {"generation": "3"}
    assert registry.generation(redis, "acme") == "1" and registry.shared_seen(redis, "acme") == "7"
    assert registry.history(redis, "acme", "sales")[-1]["event"] == "uninstall"


def test_valkey_keeps_the_newest_history_and_the_record_keeps_all(redis, store, memory_bundle_record) -> None:
    _seed(redis, store)
    for _ in range(60):
        registry.set_install_status(redis, "acme", "sales", "deployed")
        registry.write_install(redis, "acme", registry.get_install(redis, "acme", "sales"), event="reinstall")

    assert len(registry.history(redis, "acme", "sales")) == 50
    kept = [h for h in memory_bundle_record.store.history if h[0] == "acme" and h[1] == "sales"]
    assert len(kept) == 61


def test_a_write_that_raises_changes_nothing(redis, store, memory_bundle_record) -> None:
    _seed(redis, store)
    before, record_before = _dump(redis), copy.deepcopy(memory_bundle_record.store.packages)
    registry.withdraw_package(redis, publisher="platform", name="sales", bundle_version="v1", reason="CVE", by="ops")
    withdrawn_blobs = dict(store.blobs)

    with pytest.raises(registry.BundleRegistryError, match="withdrew"):
        registry.publish_package(redis, owner="platform", name="sales", bundle_version="v1", artifact_bytes=b"two",
                                 store=store)

    assert store.blobs == withdrawn_blobs  # nothing stored, nothing deleted by the refused publish
    assert ("platform", "sales", "v1") not in memory_bundle_record.store.packages
    assert record_before[("platform", "sales", "v1")]
    assert registry.withdrawn(redis, "platform", "sales")["v1"]["reason"] == "CVE"
    assert before[registry.install_key("acme", "sales")] == _dump(redis)[registry.install_key("acme", "sales")]


def test_projection_is_written_at_the_record_revision(redis, store, memory_bundle_record) -> None:
    _seed(redis, store)
    assert int(redis.get(revision_key("acme"))) == dict(memory_bundle_record.revisions())["acme"]
    assert int(redis.get(revision_key("platform"))) == dict(memory_bundle_record.revisions())["platform"]


def test_a_first_projection_lists_old_keys_with_cursor_scans_not_an_iterator(redis) -> None:
    """The platform's portal client has no scan_iter (a fresh local stack's first publish failed, 2026-10-07)."""
    from motet.core.bundles.bundle_projection import _existing_keys

    for i in range(3):
        redis.set(registry.registry_key("acme", f"stale-{i}"), "x")
    redis.set(registry.registry_key("globex", "other"), "x")

    class _Portal:
        def __init__(self, inner: MemoryRedis) -> None:
            self.inner, self.calls = inner, 0

        def smembers(self, key: str) -> Any:
            return self.inner.smembers(key)

        def scan(self, cursor: Any = 0, match: Any = None, count: Any = None) -> Any:
            self.calls += 1
            keys = sorted(k for k in self.inner.scan_iter(match=match))
            start = int(cursor)
            batch = keys[start:start + 2]
            return (0 if start + 2 >= len(keys) else start + 2), batch

    portal = _Portal(redis)
    assert _existing_keys(portal, "acme") == {registry.registry_key("acme", f"stale-{i}") for i in range(3)}
    assert portal.calls == 2

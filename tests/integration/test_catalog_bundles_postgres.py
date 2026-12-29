"""
Motet - Bundle registries on Postgres and Valkey (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The bundle registry with its real stores: ``PostgresBundleRecord``
    against the test stack's Postgres and the projection's Lua script on a
    real Valkey. A publish, install and uninstall land in the record and in
    Valkey; the record keeps every history entry; the reconcile rebuilds an
    owner after the Valkey database is flushed; two writers of one owner run
    one after the other, each at its own revision, and Valkey ends at the
    newest. A write for an owner with no tenant row is refused by the owner
    foreign keys (``BundleOwnerUnknown``), and deleting a tenant row deletes
    its registry and its bundle revision, not another tenant's.

Dependencies:
    - psycopg, redis (the test stack's Postgres and Valkey)
    - motet.core.audit.migrate: upgrade
    - motet.core.bundles: bundle_record, bundle_registry, bundle_projection

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_catalog_bundles_postgres.py -q

Notes:
    - Valkey database 13 is this file's own and is flushed; owners are
      unique per test and their rows are deleted afterwards.
"""

from __future__ import annotations

import os
import threading
import uuid
from typing import Any, Dict, Iterator, List
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.bundles import bundle_record  # noqa: E402
from motet.core.bundles import bundle_registry as registry  # noqa: E402
from motet.core.bundles.bundle_projection import reconcile_bundle_projection, revision_key  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402

TABLES = {"bundle_packages": "owner", "bundle_installs": "owner", "bundle_history": "owner",
          "bundle_withdrawn": "publisher", "bundle_images": "owner", "bundle_names": "owner",
          "bundle_claims": "publisher", "bundle_publishers": "owner"}


class _Store:
    def __init__(self) -> None:
        self.blobs: Dict[str, bytes] = {}

    def put(self, data: bytes, **_kw: Any) -> str:
        key = uuid.uuid4().hex
        self.blobs[key] = bytes(data)
        return key

    def get(self, artifact_id: str, **_kw: Any) -> Any:
        return self.blobs.get(artifact_id)

    def delete(self, artifact_id: str, **_kw: Any) -> None:
        self.blobs.pop(artifact_id, None)


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import seed_catalog, upgrade

    upgrade(PG)
    seed_catalog(PG)  # the platform tenant row, which owns the platform's registry


@pytest.fixture()
def owners(valkey: Any) -> Iterator[List[str]]:
    names = [f"bt-{uuid.uuid4().hex[:8]}", f"bt-{uuid.uuid4().hex[:8]}"]
    with psycopg.connect(PG, autocommit=True) as conn:
        for name in names:  # a registry's owner is a tenant: its row, and its place in the tenant index
            conn.execute("INSERT INTO catalog.tenants (tenant_id, name, status, description, created_at, updated_at) "
                         "VALUES (%s, %s, 'active', '', '', '')", (name, name))
    valkey.sadd("motet:tenant:index", *names)
    yield names
    with psycopg.connect(PG, autocommit=True) as conn:
        for table, column in TABLES.items():
            conn.execute(f"DELETE FROM catalog.{table} WHERE {column} = ANY(%s)", (names,))
        conn.execute("DELETE FROM catalog.revisions WHERE family = 'bundle' AND owner = ANY(%s)", (names,))
        conn.execute("DELETE FROM catalog.tenants WHERE tenant_id = ANY(%s)", (names,))


@pytest.fixture()
def record() -> Iterator[bundle_record.PostgresBundleRecord]:
    pool = PostgresPool(PG, name="catalog-bundles-it")
    rec = bundle_record.PostgresBundleRecord(pool)
    bundle_record.set_bundle_record(rec)
    yield rec
    bundle_record.set_bundle_record(None)
    pool.close()


@pytest.fixture()
def valkey() -> Iterator[Any]:
    base = urlsplit(os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1"))
    client = redis_lib.Redis.from_url(urlunsplit(base._replace(path="/13")), decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


def test_publish_install_uninstall_through_the_record(record, valkey, owners) -> None:
    publisher, tenant = owners
    store = _Store()
    registry.publish_package(valkey, owner=publisher, name="sales", bundle_version="v1", artifact_bytes=b"one",
                             store=store)
    registry.install_package(valkey, tenant_id=tenant, publisher=publisher, name="sales", bundle_version="v1",
                             store=store, installed_by="it")
    assert registry.get_install(valkey, tenant, "sales").publisher == publisher
    assert registry.installed_tenants(valkey, "sales")[tenant] == "v1"
    assert registry.fetch_package_bytes(valkey, tenant, "sales", "v1", store=store) == b"one"
    # The read a sleeping publisher's packages are answered from: the snapshot's packages, alone.
    assert record.packages(publisher) == record.snapshot(publisher)[1].packages
    assert list(record.packages(publisher)) == [("sales", "v1")]
    # The listing over every organization: the one query gives what the owners' snapshots hold.
    mine = [(o, i["name"], (p or {}).get("bundle_version")) for o, i, p in record.all_installs() if o in owners]
    assert mine == [(tenant, "sales", "v1")]
    assert record.all_installs() == bundle_record.BundleRecord.all_installs(record)

    registry.remove_install(valkey, tenant, "sales", store=store)
    assert registry.get_install(valkey, tenant, "sales") is None
    assert tenant not in registry.installed_tenants(valkey, "sales")
    assert [h["event"] for h in registry.history(valkey, tenant, "sales")] == ["install", "uninstall"]
    rev, state = record.snapshot(tenant)
    assert rev == int(valkey.get(revision_key(tenant))) and not state.installs and not state.packages


def test_a_write_for_an_owner_that_is_not_a_tenant_is_refused(record, valkey) -> None:
    """No tenant row, no registry: a write for a deleted or never-created tenant leaves nothing behind."""
    ghost = f"bt-ghost-{uuid.uuid4().hex[:8]}"
    from motet.core.records.postgres import RecordError

    with pytest.raises(RecordError, match="is not a tenant") as refused:  # the pool's error, caused by the refusal
        registry.install_package(valkey, tenant_id=ghost, publisher="platform", name="sales", bundle_version="v1")
    assert isinstance(refused.value.__cause__, bundle_record.BundleOwnerUnknown)
    with psycopg.connect(PG, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM catalog.revisions WHERE owner = %s", (ghost,)).fetchone()[0] == 0


def test_deleting_a_tenant_row_deletes_its_registry_and_bundle_revision(record, valkey, owners) -> None:
    """The owner foreign keys cascade: the deleted tenant's rows go, the other tenant's stay."""
    gone, kept = owners
    store = _Store()
    for owner in owners:
        registry.publish_package(valkey, owner=owner, name="sales", bundle_version="v1", artifact_bytes=b"one",
                                 store=store)
    registry.install_package(valkey, tenant_id=kept, publisher=kept, name="sales", bundle_version="v1",
                             store=store)
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO catalog.revisions (family, owner, rev) VALUES ('budget', %s, 1)", (gone,))
        conn.execute("DELETE FROM catalog.tenants WHERE tenant_id = %s", (gone,))

        def _rows(owner: str) -> Dict[str, int]:
            counts = {t: conn.execute(f"SELECT count(*) FROM catalog.{t} WHERE {c} = %s", (owner,)).fetchone()[0]
                      for t, c in TABLES.items()}
            counts["revisions:bundle"] = conn.execute(
                "SELECT count(*) FROM catalog.revisions WHERE family = 'bundle' AND owner = %s", (owner,)).fetchone()[0]
            return counts

        assert set(_rows(gone).values()) == {0}
        kept_rows = _rows(kept)
        assert kept_rows["bundle_packages"] == 1 and kept_rows["bundle_installs"] == 1
        assert kept_rows["revisions:bundle"] == 1
        # Other families' revisions are not tied to the tenant row (the tenant delete removes them itself).
        assert conn.execute("SELECT count(*) FROM catalog.revisions WHERE family = 'budget' AND owner = %s",
                            (gone,)).fetchone()[0] == 1
        conn.execute("DELETE FROM catalog.revisions WHERE family = 'budget' AND owner = %s", (gone,))


def test_a_flushed_owner_is_rebuilt_from_the_record(record, valkey, owners) -> None:
    publisher, tenant = owners
    store = _Store()
    registry.publish_package(valkey, owner=publisher, name="crm", bundle_version="v1", artifact_bytes=b"x",
                             store=store)
    registry.install_package(valkey, tenant_id=tenant, publisher=publisher, name="crm", bundle_version="v1",
                             store=store)
    keys_before = {k: valkey.type(k) for k in valkey.scan_iter(match=f"{tenant}:bundle_registry:*")}
    valkey.flushdb()

    report = reconcile_bundle_projection(valkey, record, force=True)

    assert tenant in report["rebuilt"] and publisher in report["rebuilt"]
    keys_after = {k: valkey.type(k) for k in valkey.scan_iter(match=f"{tenant}:bundle_registry:*")}
    assert {k: t for k, t in keys_after.items() if not k.endswith(":gen")} == keys_before
    assert registry.get_install(valkey, tenant, "crm").bundle_version == "v1"


def test_two_writers_of_one_owner_take_turns(record, valkey, owners) -> None:
    owner = owners[0]
    errors: List[BaseException] = []

    def _decline(i: int) -> None:
        try:
            registry.decline(valkey, owner, f"b{i}")
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=_decline, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    rev, state = record.snapshot(owner)
    assert rev == 8 and state.declined == {f"b{i}" for i in range(8)}
    assert int(valkey.get(revision_key(owner))) == 8
    assert set(registry.declined(valkey, owner)) == state.declined

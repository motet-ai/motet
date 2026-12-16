"""
Motet - Bundle Package Fetch Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    A leased seat holds no object storage credentials: it fetches a bundle
    package from the platform API with its lease. The route serves a
    package only from the registry of the lease's tenant, a bundle seat
    only its own bundle's, and nothing without a lease. On the seat, the
    fetch goes to the API beside the vault resolve URL, and the bytes are
    still checked against the SHA-256 in the package row. The seat's fetch
    rides the portal's pooled client and is sent once more when its pooled
    connection was already closed. A seat prefetches a set of packages in
    one batch, the largest asked first, and keeps only those that check
    out. The route reads the record on every request and keeps the bytes
    it served in memory for a while, keyed by the record's SHA-256.

Dependencies:
    - motet.interfaces.api.v1.deploy: get_bundle_package
    - motet.interfaces.api.shared.auth: get_seat_lease_principal
    - motet.core.bundles.bundle_registry: fetch_package_bytes, seat_package_url, prefetch_seat_packages,
      served_package
    - SeatRegistry over MemorySeatStore; tests.fixtures.bundle_installs, memory_redis

Usage:
    pytest tests/unit/interfaces/api/test_bundle_package_fetch.py -q

Notes:
    - The route is called as a function with the principal its dependency
      returns; no HTTP server is started.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
from fastapi import HTTPException

from motet.core.bundles import bundle_registry as registry
from motet.core.distributed.seats import registry as sr
from motet.interfaces.api.shared.auth import get_seat_lease_principal
from motet.interfaces.api.v1 import deploy as deploy_api
from tests.fixtures.bundle_installs import MemoryPackageStore, install_bundle
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PACKAGE = b"acme's package of sales at v1"


def _request(token: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(headers={"authorization": f"Bearer {token}"} if token else {}, query_params={})


@pytest.fixture()
def seats():
    seat_registry = sr.SeatRegistry(sr.MemorySeatStore())
    seat_registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    seat_registry.record_start("core_g1", role="worker", tenant_id="globex", host_id="h1")
    seat_registry.record_start("bundle_sales", role="bundle", tenant_id="acme", host_id="h1",
                               instance_key="bundle_sales", fields={"bundle_id": "sales"})
    sr.set_seat_registry(seat_registry)
    yield seat_registry
    sr.set_seat_registry(None)


@pytest.fixture()
def installed(monkeypatch: pytest.MonkeyPatch):
    redis_client, store = MemoryRedis(), MemoryPackageStore()
    monkeypatch.setattr(registry, "_artifact_store", lambda store_=None: store_ or store)
    monkeypatch.setattr(registry, "_served", OrderedDict())
    monkeypatch.setattr(registry, "_served_total", 0)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis_client)
    install_bundle(redis_client, "sales", "v1", tenants=["acme"], artifact_bytes=PACKAGE, store=store)
    install_bundle(redis_client, "crm", "v1", tenants=["acme"], artifact_bytes=b"crm", store=store)
    return SimpleNamespace(redis=redis_client, store=store)


async def _fetch(seats, seat_id: str, bundle_id: str, bundle_version: str = "v1"):
    principal = await get_seat_lease_principal(_request(seats.issue_lease(seat_id)))
    return await deploy_api.get_bundle_package(bundle_id, bundle_version=bundle_version, principal=principal)


@pytest.mark.asyncio
async def test_a_seat_is_served_its_tenants_package(seats, installed) -> None:
    response = await _fetch(seats, "core_w1", "sales")
    assert response.body == PACKAGE and response.media_type == "application/gzip"
    assert response.headers["X-Motet-Package-Sha256"] == hashlib.sha256(PACKAGE).hexdigest()


@pytest.mark.asyncio
async def test_the_route_reads_the_record_every_time_and_the_bytes_once(seats, installed, monkeypatch) -> None:
    reads = []
    real_get = installed.store.get
    monkeypatch.setattr(installed.store, "get", lambda *a, **k: reads.append(a) or real_get(*a, **k))
    for _ in range(3):
        assert (await _fetch(seats, "core_w1", "sales")).body == PACKAGE
    assert len(reads) == 1

    # The record goes: the kept bytes are not served.
    registry.remove_install(installed.redis, "acme", "sales", store=installed.store)
    registry.delete_package(installed.redis, "acme", "sales", "v1", store=installed.store)
    with pytest.raises(HTTPException) as gone:
        await _fetch(seats, "core_w1", "sales")
    assert gone.value.status_code == 404


def test_kept_package_bytes_are_bounded_by_size_and_age(monkeypatch) -> None:
    monkeypatch.setattr(registry, "_served", OrderedDict())
    monkeypatch.setattr(registry, "_served_total", 0)
    monkeypatch.setattr(registry, "SERVED_PACKAGE_CACHE_BYTES", 10)
    registry._served_keep(("acme", "a1", "s1"), b"123456")
    registry._served_keep(("acme", "a2", "s2"), b"7890")
    assert registry._served_hit(("acme", "a1", "s1")) == b"123456"
    registry._served_keep(("acme", "a3", "s3"), b"xyz")   # over 10: the least recently served goes
    assert registry._served_hit(("acme", "a2", "s2")) is None
    assert registry._served_hit(("acme", "a1", "s1")) == b"123456" and registry._served_total == 9
    registry._served_keep(("acme", "a4", "s4"), b"x" * 11)  # larger than the whole cache: not kept
    assert registry._served_hit(("acme", "a4", "s4")) is None
    monkeypatch.setattr(registry, "SERVED_PACKAGE_CACHE_SECONDS", 0.0)
    assert registry._served_hit(("acme", "a1", "s1")) is None


@pytest.mark.asyncio
async def test_a_seat_of_a_tenant_that_has_not_installed_the_bundle_is_served_nothing(seats, installed) -> None:
    with pytest.raises(HTTPException) as refused:
        await _fetch(seats, "core_g1", "sales")
    assert refused.value.status_code == 404 and "globex" in refused.value.detail
    with pytest.raises(HTTPException) as unknown:
        await _fetch(seats, "core_w1", "sales", "v9")
    assert unknown.value.status_code == 404


@pytest.mark.asyncio
async def test_a_bundle_seat_is_served_only_its_own_bundle(seats, installed) -> None:
    assert (await _fetch(seats, "bundle_sales", "sales")).body == PACKAGE
    with pytest.raises(HTTPException) as refused:
        await _fetch(seats, "bundle_sales", "crm")
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_nothing_is_served_without_a_seat_lease(seats, installed) -> None:
    for token in (None, "sl_not-a-lease", "eyJhbGciOiJSUzI1NiJ9.user.jwt"):
        with pytest.raises(HTTPException) as refused:
            await get_seat_lease_principal(_request(token))
        assert refused.value.status_code == 401


class _Answer:
    def __init__(self, status_code: int, content: bytes = b"") -> None:
        self.status_code, self.content, self.text = status_code, content, content.decode(errors="replace")


def _answering(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    """The seat's fetch goes through the portal's pooled client; ``answer`` stands in for it."""
    import motet.core.tools.portal_http as portal_http

    monkeypatch.setattr(portal_http, "portal_request", answer)


def test_a_leased_seat_asks_the_platform_and_any_other_process_reads_the_store(installed, monkeypatch) -> None:
    asked: Dict[str, Any] = {}

    def _get(method: str, url: str, *, headers: Dict[str, str], timeout: float) -> _Answer:
        asked.update(method=method, url=url, headers=headers)
        return _Answer(200, PACKAGE)

    _answering(monkeypatch, _get)
    # Not a seat: the artifact store is read, and the platform is not asked.
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    assert registry.seat_package_url("sales", "v1") is None
    assert registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1") == PACKAGE and asked == {}

    # A leased seat: the API beside the vault resolve URL, with the lease. Its store is never read.
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "https://dev.example/api/v1/vault/resolve")
    installed.store.objects.clear()
    assert registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1") == PACKAGE
    assert asked["method"] == "GET"
    assert asked["url"] == "https://dev.example/api/v1/deploy/sales/package?bundle_version=v1"
    assert asked["headers"] == {"Authorization": "Bearer sl_lease"}


def test_a_seats_fetch_is_sent_again_when_its_pooled_connection_was_closed(installed, monkeypatch) -> None:
    import httpx

    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "https://dev.example/api/v1/vault/resolve")
    calls = []

    def _get(method: str, url: str, *, headers: Dict[str, str], timeout: float) -> _Answer:
        calls.append(url)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return _Answer(200, PACKAGE)

    _answering(monkeypatch, _get)
    assert registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1") == PACKAGE
    assert len(calls) == 2

    def _refused(method: str, url: str, *, headers: Dict[str, str], timeout: float) -> _Answer:
        raise httpx.ConnectError("connection refused")

    _answering(monkeypatch, _refused)
    with pytest.raises(httpx.ConnectError):
        registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1")


def test_what_the_platform_served_is_still_checked_against_the_package_row(installed, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "http://10.0.0.1:8000/api/v1/vault/resolve")
    _answering(monkeypatch, lambda method, url, **kw: _Answer(200, b"something else"))
    with pytest.raises(registry.BundleRegistryError, match="not what was published"):
        registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1")
    _answering(monkeypatch, lambda method, url, **kw: _Answer(404))
    assert registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1") is None
    _answering(monkeypatch, lambda method, url, **kw: _Answer(403, b"another bundle"))
    with pytest.raises(registry.BundleRegistryError, match="HTTP 403"):
        registry.fetch_package_bytes(installed.redis, "acme", "sales", "v1")


def test_a_seat_prefetches_its_packages_at_once_and_leaves_out_what_it_cannot_trust(installed, monkeypatch) -> None:
    import httpx

    import motet.core.tools.portal_http as portal_http

    install_bundle(installed.redis, "ops", "v1", tenants=["acme"], artifact_bytes=b"ops", store=installed.store)
    install_bundle(installed.redis, "web", "v1", tenants=["acme"], artifact_bytes=b"web", store=installed.store)
    batches = []

    def _many(method: str, urls, *, headers: Dict[str, str], timeout: float, concurrency: int):
        batches.append((method, list(urls), headers, concurrency))
        served = {"sales": _Answer(200, PACKAGE), "crm": _Answer(200, b"not crm"), "ops": _Answer(404),
                  "web": httpx.ReadError("closed")}
        return [served[url.split("/deploy/")[1].split("/")[0]] for url in urls]

    monkeypatch.setattr(portal_http, "portal_request_many", _many)
    wanted = [("acme", "crm", "v1"), ("acme", "ops", "v1"), ("acme", "sales", "v1"), ("acme", "web", "v1"),
              ("acme", "absent", "v1")]
    # Not a seat: nothing is fetched, the loads read the store themselves.
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    assert registry.prefetch_seat_packages(installed.redis, wanted) == {} and batches == []

    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "https://dev.example/api/v1/vault/resolve")
    # One batch with the lease, for the packages that have a record; only the one that checks out is kept.
    assert registry.prefetch_seat_packages(installed.redis, wanted) == {("sales", "v1"): PACKAGE}
    (method, urls, headers, concurrency), = batches
    assert method == "GET" and headers == {"Authorization": "Bearer sl_lease"}
    assert concurrency == registry.PACKAGE_PREFETCH_CONCURRENCY
    # The largest is asked first, so it does not wait behind the small ones; ties keep their order.
    assert [u.split("/deploy/")[1].split("/")[0] for u in urls] == ["sales", "crm", "ops", "web"]

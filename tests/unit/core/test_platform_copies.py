"""
Motet - Copies of platform data in every tenant (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    A tenant's seats read no platform key: the platform's workflows and the
    preview relay's announcement reach them as ``{tenant}:platform_catalog:``
    copies. A write to the platform key reaches every tenant's copy, a
    deletion deletes them, a new tenant gets every copy, the reconcile
    refreshes a copy that is behind, and a seat's reads (workflows, the
    relay) touch only its tenant's keys. Writing the copies wakes no
    sleeping tenant from any process (the preview relay's start, whose
    logins all wake, did at every deploy): sleepers are skipped, an
    ``ASLEEP`` answer is a skip, and the reconcile brings a woken tenant's
    copies up to date. A gateway on a build without a copied family refuses
    its keys: that family waits in that tenant, with one warning, and no
    other family or tenant waits with it.

Dependencies:
    - motet.core.tenancy.platform_copies, motet.core.workflow.user_catalog, motet.core.previews.store
    - tests.fixtures.memory_redis / plane_guard
    - motet.core.distributed.tenant_valkey_sleep: the asleep set, waking and sweep contexts
    - motet.core.valkey_gateway.planes: the key families a gateway carries

Usage:
    pytest tests/unit/core/test_platform_copies.py -q
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List

import pytest

from motet.core.tenancy import platform_copies as pc
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    client.sadd("motet:tenant:index", "acme", "globex")
    for target in ("motet.core.distributed.redis_manager.get_sync_redis_client",
                   "motet.core.distributed.redis_manager.get_sync_binary_redis_client",
                   "motet.core.distributed.redis_manager.get_redis_client"):
        monkeypatch.setattr(target, lambda *_a, **_k: client, raising=False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    return client


def _as_seat(monkeypatch: pytest.MonkeyPatch, tenant: str) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: tenant)


def test_a_platform_write_reaches_every_tenants_copy_and_a_delete_removes_them(redis: MemoryRedis) -> None:
    redis.hset("platform:preview_relay", mapping={"base_url": "https://p.example", "dial": "relay:7000"})
    assert pc.copy_platform_keys(["platform:preview_relay"], redis=redis) == 2
    for tenant in ("acme", "globex"):
        assert redis.hgetall(f"{tenant}:platform_catalog:preview_relay") == redis.hgetall("platform:preview_relay")
    redis.delete("platform:preview_relay")
    pc.copy_platform_keys(["platform:preview_relay"], redis=redis)
    assert not redis.exists("acme:platform_catalog:preview_relay", "globex:platform_catalog:preview_relay")


def test_a_new_tenant_gets_every_copy_and_the_reconcile_refreshes_one_behind(redis: MemoryRedis) -> None:
    redis.set("platform:user_wf:user.report", "{}")
    redis.sadd("platform:user_wf:index", "user.report")
    redis.set("platform:user_wf:rev", "3")
    assert pc.seed_tenant("initech", redis=redis) == 3
    assert redis.smembers("initech:platform_catalog:user_wf:index") == {"user.report"}

    report = pc.reconcile_copies(redis=redis)  # acme and globex hold nothing yet
    assert set(report["refreshed"]) == {"acme", "globex"}
    assert pc.reconcile_copies(redis=redis) == {"refreshed": {}, "refused": {}}
    redis.set("platform:user_wf:rev", "4")
    assert set(pc.reconcile_copies(redis=redis)["refreshed"]) == {"acme", "globex"}


def test_a_seat_reads_its_own_copy_and_a_fleet_process_the_platform_key(redis: MemoryRedis,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    assert pc.read_key("platform:preview_relay") == "platform:preview_relay"
    _as_seat(monkeypatch, "acme")
    assert pc.read_key("platform:preview_relay") == "acme:platform_catalog:preview_relay"
    with pytest.raises(ValueError):
        pc.copy_key("acme", "platform:cmd:meta:c1")


def test_the_platforms_workflows_reach_a_seat_through_its_copy(redis: MemoryRedis,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workflow import user_catalog as uc

    monkeypatch.setattr(uc, "sync_user_workflow_discovery", lambda *a, **k: None)
    from types import SimpleNamespace

    uc.persist_user_workflow(SimpleNamespace(workflow_id="user.report", to_dict=lambda: {"workflow_id": "user.report"}),
                             tenant_id="platform")
    assert redis.exists("acme:platform_catalog:user_wf:user.report")

    _as_seat(monkeypatch, "acme")
    seen: Dict[str, Any] = {}
    real_get = redis.get

    def _get(key: str) -> Any:
        seen.setdefault("keys", []).append(key)
        return real_get(key)

    monkeypatch.setattr(redis, "get", _get)
    assert uc.fetch_user_workflow_dict("user.report", tenant_id="platform")["workflow_id"] == "user.report"
    assert uc.list_user_workflow_ids("platform") == ["user.report"]
    assert all(k.startswith("acme:") for k in seen["keys"])


def test_a_seat_finds_the_relay_in_its_copy(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.previews.store import PreviewStore, RelaySettings

    store = PreviewStore(redis)
    store.announce_relay(RelaySettings(base_url="https://p.example", dial="relay:7000"))
    _as_seat(monkeypatch, "acme")
    redis.delete("platform:preview_relay")  # the seat never reads the platform's key
    assert store.relay() == RelaySettings(base_url="https://p.example", dial="relay:7000")


def test_a_tenants_copies_are_one_transaction_with_each_version_key_last(redis: MemoryRedis,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    redis.set("platform:user_wf:rev", "5")
    redis.set("platform:user_wf:user.report", "{}")
    restored: List[str] = []
    transactions: List[bool] = []
    real_pipeline = redis.pipeline

    def _pipeline(transaction: bool = True) -> Any:
        pipe = real_pipeline(transaction=transaction)
        transactions.append(transaction)
        real_restore = pipe.restore

        def _restore(key: str, *args: Any, **kwargs: Any) -> Any:
            restored.append(key)
            return real_restore(key, *args, **kwargs)

        pipe.restore = _restore
        return pipe

    monkeypatch.setattr(redis, "pipeline", _pipeline)
    pc.copy_platform_keys(["platform:user_wf:rev", "platform:user_wf:user.report"], redis=redis,
                          tenant_ids=["acme"])
    assert restored == ["acme:platform_catalog:user_wf:user.report", "acme:platform_catalog:user_wf:rev"]
    assert True in transactions  # the tenant's writes are one MULTI


def test_seeding_a_family_drops_the_copy_of_a_key_the_platform_deleted(redis: MemoryRedis) -> None:
    redis.set("platform:user_wf:rev", "5")
    redis.set("platform:user_wf:user.report", "{}")
    pc.seed_tenant("acme", redis=redis)
    redis.delete("platform:user_wf:user.report")  # its copy step was lost
    redis.set("platform:user_wf:rev", "6")
    assert pc.reconcile_copies(redis=redis)["refreshed"]["acme"] == ["user_wf"]
    assert not redis.exists("acme:platform_catalog:user_wf:user.report")
    assert redis.get("acme:platform_catalog:user_wf:rev") == "6"


@pytest.fixture
def asleep(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Sleep on, the asleep set on ``redis``; returns a setter for which tenants sleep."""
    from motet.core.distributed import tenant_valkey_sleep as sleep
    from motet.core.distributed import tenant_valkeys as tv

    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    monkeypatch.setattr(tv, "_platform", lambda: redis)

    def _set(*tenants: str) -> None:
        redis.delete(sleep.ASLEEP_KEY)
        if tenants:
            redis.sadd(sleep.ASLEEP_KEY, *tenants)
        sleep._ASLEEP["at"] = -1e9

    _set()
    return _set


def _recorded_writes(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Each tenant ``_write_tenant`` writes, with whether its logins were a sweep's (they do not wake)."""
    from motet.core.distributed import tenant_valkey_sleep as sleep

    writes: List[Any] = []
    real = pc._write_tenant

    def _write(client: Any, tenant: str, dumps: Any, stale: Any = ()) -> int:
        writes.append((tenant, sleep.in_sweep()))
        return real(client, tenant, dumps, stale)

    monkeypatch.setattr(pc, "_write_tenant", _write)
    return writes


def test_the_relays_announcement_at_its_start_wakes_no_sleeping_tenant(
    redis: MemoryRedis, asleep: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """dev-ovh, 2026-11-06: the preview relay announced itself at each deploy's start into every tenant through
    logins that woke each sleeping one. Copies are platform upkeep: sleepers are left out, and the writes' logins
    are a sweep's whatever the context."""
    from motet.core.distributed import tenant_valkey_sleep as sleep
    from motet.core.previews.store import PreviewStore, RelaySettings

    asleep("acme")
    writes = _recorded_writes(monkeypatch)
    PreviewStore(redis).announce_relay(RelaySettings(base_url="https://p.example", dial="relay:7000"))
    with sleep.waking("acme"):  # even inside acme's own work (a command publishing a workflow)
        pc.copy_platform_keys(["platform:preview_relay"], redis=redis)
        pc.copy_platform_keys(["platform:preview_relay"], redis=redis, tenant_ids=["acme", "globex"])
    assert writes == [("globex", True)] * 3
    assert not redis.exists("acme:platform_catalog:preview_relay")

    asleep()  # acme woke: the catalog pass's reconcile brings its copy up
    assert pc.reconcile_copies(redis=redis) == {"refreshed": {"acme": ["preview_relay"]}, "refused": {}}
    assert redis.hgetall("acme:platform_catalog:preview_relay") == redis.hgetall("platform:preview_relay")


def test_a_tenant_that_answers_asleep_is_skipped_and_any_other_failure_raises(
    redis: MemoryRedis, asleep: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tenant asleep since the set was read (or a set that could not be read) answers ASLEEP: a skip, not a wake."""
    redis.hset("platform:preview_relay", mapping={"base_url": "https://p.example", "dial": "relay:7000"})

    def _write(client: Any, tenant: str, dumps: Any, stale: Any = ()) -> int:
        if tenant == "acme":
            raise ConnectionError("ASLEEP tenant 'acme''s Valkey is asleep")
        return 1

    monkeypatch.setattr(pc, "_write_tenant", _write)
    assert pc.copy_platform_keys(["platform:preview_relay"], redis=redis) == 1
    monkeypatch.setattr(pc, "_write_tenant", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("LOADING")))
    with pytest.raises(RuntimeError, match="LOADING"):
        pc.copy_platform_keys(["platform:preview_relay"], redis=redis)


def test_the_reconcile_leaves_a_sleeping_tenant_asleep_in_tenant_work_too(
    redis: MemoryRedis, asleep: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_valkey_sleep as sleep

    redis.set("platform:user_wf:rev", "3")
    asleep("acme")
    seen: List[Any] = []
    real = pc.seed_tenant
    monkeypatch.setattr(pc, "seed_tenant", lambda tenant, **kw: seen.append((tenant, sleep.in_sweep())) or real(tenant, **kw))
    with sleep.waking():
        assert set(pc.reconcile_copies(redis=redis)["refreshed"]) == {"globex"}
    assert seen == [("globex", True)]


def _older_gateway(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, *tenants: str) -> List[str]:
    """``tenants``' gateway is on a build without the docs index family: it answers NOPERM for those keys.

    Returns the list to clear when the gateway is updated.
    """
    from redis.exceptions import NoPermissionError

    behind = list(tenants)

    def _guard(name: str) -> None:
        real = getattr(redis, name)

        def _call(key: str, *args: Any, **kwargs: Any) -> Any:
            tenant, _, rest = str(key).partition(":")
            if tenant in behind and rest.startswith("docs_index"):
                raise NoPermissionError(f"NOPERM {name}: no key family covers {key!r}")
            return real(key, *args, **kwargs)

        monkeypatch.setattr(redis, name, _call)

    for name in ("dump", "restore", "delete"):
        _guard(name)
    return behind


def test_a_family_one_gateway_refuses_holds_back_no_other_family_or_tenant(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dev-ovh, 2026-12-10: the deploy that added the docs index restarted the platform before the second seat
    host's gateway. Every pass was refused at the first tenant on that host and stopped there, for about five
    minutes, with an error each pass."""
    from structlog.testing import capture_logs

    redis.set("platform:user_wf:rev", "3")
    redis.set("motet:docs_index:data", "index")
    redis.set("motet:docs_index:current", "v1")
    behind = _older_gateway(redis, monkeypatch, "acme")

    with capture_logs() as logs:
        report = pc.reconcile_copies(redis=redis)
    assert report["refused"] == {"acme": ["docs_index"]}
    assert report["refreshed"] == {"acme": ["user_wf"], "globex": ["user_wf", "docs_index"]}
    assert redis.get("acme:platform_catalog:user_wf:rev") == "3" and redis.get("globex:docs_index:version") == "v1"
    [warning] = [entry for entry in logs if entry["log_level"] in ("warning", "error")]
    assert (warning["event"], warning["log_level"], warning["families"], warning["sample"]) == (
        "platform_copies_refused", "warning", ["docs_index"], ["acme"])

    # Still refused: nothing to refresh, the same family named again.
    assert pc.reconcile_copies(redis=redis) == {"refreshed": {}, "refused": {"acme": ["docs_index"]}}

    behind.clear()  # the host's gateway is updated: the next pass brings the copy up
    assert pc.reconcile_copies(redis=redis) == {"refreshed": {"acme": ["docs_index"]}, "refused": {}}
    assert redis.get("acme:docs_index") == "index" and redis.get("acme:docs_index:version") == "v1"


def test_a_write_skips_a_tenant_whose_gateway_refuses_it_and_reaches_the_rest(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from structlog.testing import capture_logs

    redis.set("motet:docs_index:data", "index")
    redis.set("motet:docs_index:current", "v1")
    _older_gateway(redis, monkeypatch, "acme")
    with capture_logs() as logs:
        assert pc.copy_platform_keys(["motet:docs_index:data", "motet:docs_index:current"], redis=redis) == 2
    assert redis.get("globex:docs_index:version") == "v1" and not redis.exists("acme:docs_index:version")
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert (warning["event"], warning["what"], warning["families"], warning["sample"]) == (
        "platform_copies_refused", "write", ["docs_index"], ["acme"])


def test_an_error_that_is_not_a_refusal_stops_the_reconcile(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import ResponseError

    real = redis.dump

    def _dump(key: str) -> Any:
        if str(key).startswith("acme:"):
            raise ResponseError("LOADING Valkey is loading the dataset in memory")
        return real(key)

    monkeypatch.setattr(redis, "dump", _dump)
    with pytest.raises(ResponseError, match="LOADING"):
        pc.reconcile_copies(redis=redis)


def test_every_copied_key_is_in_a_family_the_gateway_carries() -> None:
    """A copy the inventory does not declare would be refused by every gateway, on every pass."""
    from motet.core.valkey_gateway.planes import plane_of

    for family in pc.COPIED_FAMILIES:
        for source in family.keys:
            key = pc.copy_key("acme", source + ("some.name" if source.endswith(":") else ""))
            plane = plane_of(key)
            assert (plane.name, plane.tenant_id) == ("tenant", "acme"), key

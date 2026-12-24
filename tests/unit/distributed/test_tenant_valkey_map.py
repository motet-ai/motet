"""
Motet - Tenant Valkey map tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The platform's map of tenant Valkeys: the password is minted once as a
    platform-private vault row, provisioning starts the seat with it and
    writes where the seat runs, the fleet URL goes to the host's gateway as
    ``fleet:<T>`` (else to the slot's address) with that password, a tenant
    with no entry has no URL, the map key is on the platform plane and
    holds only the class and the sealed password (where the Valkey serves
    is its seat's record, read with it), a mapped tenant whose seat has no
    record is refused, the catalog pass maps a Valkey for each known
    tenant that has none, and a boot starts again each Valkey whose record
    says it runs while its seat backend runs no such seat.

Dependencies:
    - motet.core.distributed.tenant_valkeys
    - tests.fixtures.memory_redis.MemoryRedis (the platform Valkey)
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_tenant_valkey_map.py -q

Notes:
    - The vault is a dict-backed fake with the service's two calls.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed import tenant_valkeys as tv
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry
from motet.core.valkey_gateway.planes import plane_of
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.stores: List[Dict[str, Any]] = []

    def read_platform_row(self, credential_id: str) -> Optional[tuple]:
        return ({}, self.rows[credential_id]) if credential_id in self.rows else None

    def store_credential(self, **kwargs: Any) -> bool:
        self.stores.append(kwargs)
        if kwargs["if_absent"] and kwargs["credential_id"] in self.rows:
            return False
        self.rows[kwargs["credential_id"]] = dict(kwargs["credential_data"])
        return True


class _Seal:
    def encrypt_credential(self, data: Dict[str, Any], binding: str) -> str:
        return "sealed:" + data["password"]

    def decrypt_credential(self, sealed: str, binding: str) -> Dict[str, Any]:
        return {"password": sealed[len("sealed:"):]}


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(tv, "_platform", lambda: redis)
    monkeypatch.setattr(tv, "_seal", lambda: _Seal())
    tv._URLS.clear()
    return redis


@pytest.fixture
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.upsert_host(SeatHost(host_id="h2", agent_url="http://h2:9400"))
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def test_the_password_is_minted_once_as_a_platform_row() -> None:
    vault = _Vault()
    first = tv.ensure_password("acme", vault)
    assert len(first) >= 32 and tv.ensure_password("acme", vault) == first
    assert len(vault.stores) == 1
    stored = vault.stores[0]
    assert stored["credential_id"] == "platform:valkey:tenant:acme" and stored["tenant_id"] is None
    assert tv.ensure_password("globex", vault) != first


def _put_record(redis: MemoryRedis, tid: str, host_id: str, state: str = "running", **fields: str) -> None:
    """The Valkey seat's record as the registry stores it, on the platform Valkey the map is read from."""
    from dataclasses import asdict

    from motet.core.distributed.seats.registry import SeatRecord, record_key
    from motet.core.distributed.seats.roles import valkey_seat_id

    record = SeatRecord(seat_id=valkey_seat_id(tid), role="valkey", tenant_id=tid, host_id=host_id, state=state,
                        fields=dict(fields))
    redis.set(record_key(record.seat_id), json.dumps(asdict(record)))


def test_provisioning_starts_the_seat_with_its_password_and_maps_it(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed.seats.roles import valkey_seat_id

    vault = _Vault()
    started: List[Dict[str, Any]] = []

    def _ensure(*, tenant_id: str, password: str, size_class: str, blank: bool = False) -> Dict[str, Any]:
        assert not blank  # only the restart after the fence is blank
        started.append({"tenant_id": tenant_id, "password": password, "size_class": size_class})
        _put_record(platform, tenant_id, "h2", volume_id=valkey_seat_id(tenant_id), size_class=size_class,
                    service_host="10.77.6.2", service_port="6379", gateway_host="10.99.0.2", gateway_port="6390",
                    gateway_db="1")
        return {"seat_id": valkey_seat_id(tenant_id)}

    monkeypatch.setattr("motet.core.distributed.seats.tenant.ensure_tenant_valkey_seat", _ensure)
    monkeypatch.setattr(tv, "advance_fence", lambda tid, fresh=False, levels=None: "first")  # test_tenant_valkey_sleep holds the fence
    entry = tv.provision_tenant_valkey("acme", vault=vault)
    password = vault.rows["platform:valkey:tenant:acme"]["password"]
    assert started == [{"tenant_id": "acme", "password": password, "size_class": "small"}]
    assert (entry.seat_id, entry.host_id, entry.fleet_address) == (valkey_seat_id("acme"), "h2", ("10.99.0.2", 6390))
    assert tv.read_entry("acme") == entry
    # The map keeps only what the record does not: the class and the sealed password.
    assert json.loads(platform.get(tv.map_key("acme"))) == {"size_class": "small", "password_sealed": "sealed:" + password}
    assert plane_of(tv.map_key("acme")).name == "platform"
    # A start that names no class keeps the class the Valkey was stepped up to.
    platform.set(tv.map_key("acme"), json.dumps({"size_class": "medium", "password_sealed": "sealed:" + password}))
    assert tv.provision_tenant_valkey("acme", vault=vault).size_class == "medium"
    assert started[-1]["size_class"] == "medium"
    # A lookup reads the entry and the record and opens the sealed password: no vault read.
    vault.rows.clear()
    assert tv.tenant_valkey_url("acme") == f"redis://fleet-nowake%3Aacme:{password}@10.99.0.2:6390/1"
    assert tv.tenant_valkey_url("globex") == ""
    # The Valkey moves (a wake on another host): the next lookup follows its record, with no map write.
    _put_record(platform, "acme", "h3", service_host="10.77.9.2", service_port="6379", gateway_host="10.99.0.3",
                gateway_port="6390", gateway_db="1")
    tv._URLS.clear()
    assert tv.tenant_valkey_url("acme").endswith("@10.99.0.3:6390/1")


def test_a_mapped_tenant_whose_seat_has_no_record_is_refused(platform: MemoryRedis) -> None:
    platform.set(tv.map_key("acme"), json.dumps({"size_class": "small", "password_sealed": "sealed:pw"}))
    entry = tv.read_entry("acme")
    assert entry is not None and not entry.recorded and entry.size_class == "small"
    with pytest.raises(tv.TenantValkeyNotRecorded):
        tv.tenant_valkey_url("acme")


def test_a_single_host_stack_reaches_it_at_its_slot_address() -> None:
    entry = tv.TenantValkey(tenant_id="acme", seat_id="valkey_abc", size_class="xsmall", password_sealed="sealed:pw",
                            host_id="h1", local_host="10.77.6.2", local_port=6379)
    assert entry.fleet_address == ("10.77.6.2", 6379)
    assert entry.fleet_url("pw") == "redis://:pw@10.77.6.2:6379/0"
    with pytest.raises(tv.TenantValkeyMapUnreadable):  # mapped but unreadable: refused, not sent anywhere else
        tv.TenantValkey.resolve("acme", '{"tenant_id": "acme"}', None)


def _entry(tid: str, size_class: str) -> "tv.TenantValkey":
    return tv.TenantValkey(tenant_id=tid, seat_id=f"valkey_{tid}", size_class=size_class, password_sealed="sealed:pw",
                           host_id="h1", local_host="10.77.1.2", local_port=6379)


def test_a_valkeys_fill_is_its_memory_or_its_aof_against_half_its_volume() -> None:
    usage = tv.TenantValkeyUsage(used_bytes=100, maxmemory_bytes=200, aof_bytes=300, volume_bytes=1000)
    assert (usage.memory_ratio, usage.disk_ratio, usage.ratio) == (0.5, 0.6, 0.6)
    assert [tv.next_class(c) for c in ("xsmall", "small", "medium", "large", "xlarge", "")] == [
        "small", "medium", "large", "xlarge", "", ""]


def test_the_check_steps_up_at_once_when_nearly_full_and_when_idle_when_filling(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = {"busy-near": _entry("busy-near", "xsmall"), "busy-filling": _entry("busy-filling", "small"),
               "idle-filling": _entry("idle-filling", "xsmall"), "roomy": _entry("roomy", "xsmall"),
               "largest": _entry("largest", "xlarge"), "down": _entry("down", "xsmall")}
    ratios = {"busy-near": 0.96, "busy-filling": 0.85, "idle-filling": 0.82, "roomy": 0.3, "largest": 0.9}

    def _usage(entry):
        if entry.tenant_id == "down":
            raise ConnectionError("refused")
        return tv.TenantValkeyUsage(used_bytes=int(ratios[entry.tenant_id] * 1000), maxmemory_bytes=1000,
                                    aof_bytes=0, volume_bytes=1 << 30)

    stepped: List[str] = []
    monkeypatch.setattr(tv, "mapped_tenants", lambda client=None: sorted(entries))
    monkeypatch.setattr(tv, "read_entry", lambda tid, client=None: entries[tid])
    monkeypatch.setattr(tv, "read_usage", _usage)
    monkeypatch.setattr(tv, "_idle", lambda tid: tid == "idle-filling")
    monkeypatch.setattr(tv, "step_up", lambda tid, reason: stepped.append(tid) or _entry(tid, tv.next_class(entries[tid].size_class)))
    report = tv.check_tenant_valkeys()
    assert sorted(stepped) == ["busy-near", "idle-filling"]
    assert report["stepped"]["busy-near"] == {"from": "xsmall", "to": "small", "ratio": 0.96}
    assert set(report["waiting"]) == {"busy-filling"} and set(report["full"]) == {"largest"}
    assert set(report["errors"]) == {"down"} and report["checked"] == 5
    stepped.clear()
    assert tv.check_tenant_valkeys(step=False)["stepped"] == {} and stepped == []


def _answer_setup(monkeypatch: pytest.MonkeyPatch, entries: Dict[str, Any], answers: Dict[str, List[Any]]):
    """The answer check over ``entries`` with each tenant's answers scripted (an exception is raised); its restarts."""
    platform = MemoryRedis()
    restarts: List[str] = []

    def _ask(entry) -> None:
        answer = answers[entry.tenant_id].pop(0)
        if isinstance(answer, Exception):
            raise answer

    monkeypatch.setattr(tv, "_platform", lambda: platform)
    monkeypatch.setattr(tv, "mapped_tenants", lambda client=None: sorted(entries))
    monkeypatch.setattr(tv, "read_entry", lambda tid, client=None: entries[tid])
    monkeypatch.setattr(tv, "ask", _ask)
    monkeypatch.setattr(tv, "restart_not_answering", lambda tid, reason: restarts.append(tid) or entries[tid])
    return platform, restarts


def test_a_running_valkey_silent_on_two_passes_in_a_row_is_alarmed_and_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    import redis

    dead = redis.ResponseError("gateway cannot reach the datastore")
    hung = redis.TimeoutError("Timeout reading from socket")
    gone = redis.AuthenticationError("invalid username-password pair or user is disabled.")
    asleep = redis.ResponseError("ASLEEP tenant 'asleep''s Valkey is asleep")
    names = ("blip", "dead", "hung", "gone", "fine", "asleep", "unrecorded")
    entries = {t: replace(_entry(t, "small"), state="running") for t in names}
    entries["stopped"] = replace(_entry("stopped", "small"), state="stopped")
    unrecorded = tv.TenantValkeyNotRecorded("no record")
    answers = {"blip": [hung, None, hung], "dead": [dead, dead], "hung": [hung, hung], "gone": [gone, dead],
               "fine": [None, None, None], "asleep": [asleep, asleep, asleep], "unrecorded": [unrecorded] * 3, "stopped": []}
    platform, restarts = _answer_setup(monkeypatch, entries, answers)
    monkeypatch.setattr(tv, "RESTARTS_PER_PASS", 5)
    # The first pass to find a Valkey silent notes it and restarts nothing. One that sleeps or whose record does
    # not say running is not counted silent, and one with no record is an error of the pass.
    report = tv.check_tenant_valkeys_answer()
    assert restarts == [] and set(report["silent"]) == {"blip", "dead", "gone", "hung"}
    assert report["checked"] == 1 and report["not_running"] == 2 and set(report["errors"]) == {"unrecorded"}
    assert platform.hgetall("motet:alarms:tenant_valkey_not_answering") == {}
    assert 0 < platform.ttl(tv.silent_key("dead")) <= 90
    # Silent again on the next pass: alarmed and restarted. One that answered is forgotten.
    report = tv.check_tenant_valkeys_answer()
    assert restarts == ["dead", "gone", "hung"] and report["restarted"] == restarts and report["silent"] == {}
    assert platform.hgetall("motet:alarms:tenant_valkey_not_answering") == {"dead": "1", "gone": "1", "hung": "1"}
    assert not platform.exists(tv.silent_key("blip")) and not platform.exists(tv.silent_key("dead"))
    # Silent after an answer starts over.
    answers.update({"dead": [None], "hung": [None], "gone": [None]})
    report = tv.check_tenant_valkeys_answer()
    assert set(report["silent"]) == {"blip"} and report["restarted"] == [] and report["checked"] == 4


def test_a_pass_restarts_a_few_silent_valkeys_and_a_failed_restart_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import redis

    dead = redis.ResponseError("gateway cannot reach the datastore")
    names = [f"t{i}" for i in range(5)]
    entries = {t: replace(_entry(t, "small"), state="running") for t in names}
    platform, restarts = _answer_setup(monkeypatch, entries, {t: [dead] * 3 for t in names})

    def _restart(tid: str, reason: str):
        if tid == "t1":
            raise RuntimeError("its host does not answer")
        restarts.append(tid)
        return entries[tid]

    monkeypatch.setattr(tv, "restart_not_answering", _restart)
    assert set(tv.check_tenant_valkeys_answer()["silent"]) == set(names)
    report = tv.check_tenant_valkeys_answer()
    assert restarts == ["t0", "t2"] and report["restarted"] == ["t0", "t2"]
    assert report["restart_failed"] == {"t1": "RuntimeError: its host does not answer"}
    # Every one is alarmed; those past the pass's limit and the failed one are still noted, for the next pass.
    assert set(platform.hgetall("motet:alarms:tenant_valkey_not_answering")) == set(names)
    assert set(report["silent"]) == {"t3", "t4"} and platform.exists(tv.silent_key("t1"))
    entries.pop("t0"), entries.pop("t2")
    restarts.clear()
    report = tv.check_tenant_valkeys_answer()
    assert restarts == ["t3", "t4"] and set(report["restart_failed"]) == {"t1"}


def test_the_answer_check_sends_one_ping_with_a_short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    import redis

    made: List[Any] = []

    class _Client:
        def ping(self) -> bool:
            made.append("ping")
            return True

        def close(self) -> None:
            made.append("close")

    monkeypatch.setattr(tv, "tenant_valkey_url", lambda tid: f"redis://gateway/{tid}")
    monkeypatch.setattr(redis.Redis, "from_url", classmethod(lambda cls, url, **kw: made.append((url, kw)) or _Client()))
    tv.ask(_entry("acme", "small"))
    retry = made[0][1].pop("retry")
    assert retry.get_retries() == 0  # the client's own three retries would wait it out four times over
    wait = {"socket_timeout": tv.ANSWER_TIMEOUT_S, "socket_connect_timeout": tv.ANSWER_TIMEOUT_S}
    assert made == [("redis://gateway/acme", wait), "ping", "close"]


def test_a_restart_stops_the_seat_by_force_and_starts_it_in_its_class(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Any] = []
    monkeypatch.setattr(tv, "read_entry", lambda tid, client=None: _entry(tid, "medium"))
    answer = {"success": True, "note": "quiesce_timeout_stopped"}
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False, quiesce_wait_seconds=None:
                        calls.append(("stop", tenant_id, force, quiesce_wait_seconds)) or answer)
    monkeypatch.setattr(tv, "provision_tenant_valkey",
                        lambda tid, size_class="", vault=None: calls.append(("start", tid, size_class)) or _entry(tid, size_class))
    assert tv.restart_not_answering("acme", reason="test").size_class == "medium"
    # A silent guest gets a short wait to quiesce, not the host's three minutes.
    assert calls == [("stop", "acme", True, tv.SILENT_QUIESCE_WAIT_S), ("start", "acme", "medium")]
    calls.clear()
    answer.update({"success": False, "error": "host down"})
    with pytest.raises(RuntimeError, match="did not stop for its restart: host down"):
        tv.restart_not_answering("acme", reason="test")
    assert calls == [("stop", "acme", True, tv.SILENT_QUIESCE_WAIT_S)]


def test_a_step_up_parks_the_valkey_then_starts_it_on_the_next_class(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Any] = []
    monkeypatch.setattr(tv, "read_entry", lambda tid, client=None: _entry(tid, "small"))
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False: calls.append(("park", tenant_id, force)) or {"success": True})
    monkeypatch.setattr(tv, "provision_tenant_valkey",
                        lambda tid, size_class="", vault=None: calls.append(("start", tid, size_class)) or _entry(tid, size_class))
    monkeypatch.setattr(tv, "write_entry", lambda entry, client=None: calls.append(("map", entry.size_class)))
    assert tv.step_up("acme", reason="test").size_class == "medium"
    # The map names the new class before the sleep (a wake that races the step-up starts that class).
    # Forced: a step-up does not wait for the gateway's clients.
    assert calls == [("map", "medium"), ("park", "acme", True), ("start", "acme", "medium")]
    calls.clear()
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False: {"success": False, "error": "busy"})
    with pytest.raises(RuntimeError, match="did not go to sleep"):
        tv.step_up("acme", reason="test")
    assert calls == [("map", "medium"), ("map", "small")]  # a failed sleep puts the old class back
    monkeypatch.setattr(tv, "read_entry", lambda tid, client=None: _entry(tid, "xlarge"))
    with pytest.raises(RuntimeError, match="largest class"):
        tv.step_up("acme", reason="test")


def test_the_platform_and_the_host_name_the_same_valkey_classes() -> None:
    import sys
    from pathlib import Path

    from motet.core.distributed.seats.roles import SIZE_CLASSES, VALKEY_CLASSES, VALKEY_VOLUME_BYTES

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "hosting" / "firecracker" / "src"))
    from motet_firecracker.bake.roles import VALKEY_VOLUME_SIZES

    assert tuple(VALKEY_VOLUME_SIZES) == VALKEY_CLASSES and all(c in SIZE_CLASSES for c in VALKEY_CLASSES)
    assert {c: VALKEY_VOLUME_BYTES[c] >> 30 for c in VALKEY_CLASSES} == {
        c: int(size.rstrip("G")) for c, size in VALKEY_VOLUME_SIZES.items()}


def test_the_seal_is_its_own_key_never_the_vaults_master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    tv._SEAL.clear()
    monkeypatch.delenv(tv.ENV_SEAL_KEY, raising=False)
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "the-vault-master-key")
    with pytest.raises(RuntimeError, match="MOTET_TENANT_VALKEY_SEAL_KEY is not set"):
        tv._seal()
    monkeypatch.setenv(tv.ENV_SEAL_KEY, "a-seal-key")
    sealed = tv._seal().encrypt_credential({"password": "pw"}, tv._binding("acme"))
    entry = tv.TenantValkey(tenant_id="acme", seat_id="s", size_class="c", password_sealed=sealed)
    assert tv._open_password(entry) == "pw"
    with pytest.raises(RuntimeError):  # one tenant's password put in another tenant's entry
        tv._open_password(tv.replace(entry, tenant_id="globex"))
    tv._SEAL.clear()


def test_each_known_tenant_without_a_valkey_gets_one(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalog pass maps a Valkey for each tenant the record knows that has none; running, platform and failing ones are left."""
    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    for tid in ("acme", "lost"):
        platform.set(tv.map_key(tid), json.dumps({"size_class": "medium", "password_sealed": "sealed:pw"}))
    _put_record(platform, "acme", "h1", service_host="10.77.1.2", service_port="6379")
    started: List[tuple] = []

    def _provision(tid: str, size_class: str = "") -> None:
        if tid == "broken":
            raise RuntimeError("no host")
        started.append((tid, size_class))

    monkeypatch.setattr(tv, "provision_tenant_valkey", _provision)
    report = tv.provision_missing(["acme", "platform", "globex", "broken", "Globex", "lost"])
    # A seat whose record is gone starts again at the class its entry keeps.
    assert started == [("globex", ""), ("lost", "medium")] and report["provisioned"] == ["globex", "lost"]
    assert list(report["errors"]) == ["broken"]
    # A test stack's tenants all live on its one instance: nothing is provisioned.
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", "redis://redis-tenant:6379/1")
    assert tv.provision_missing(["initech"]) == {"provisioned": [], "errors": {}}


def test_a_boot_starts_again_each_valkey_whose_record_runs_and_whose_seat_does_not(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stack down and up again keeps its records ("running") and volumes but not its seat containers."""
    from motet.core.distributed.seats.roles import valkey_seat_id

    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    tenants = ("up", "gone", "asleep", "unrecorded", "broken")
    for tid in tenants:
        platform.set(tv.map_key(tid), json.dumps({"size_class": "small", "password_sealed": "sealed:pw"}))
    for tid in ("up", "gone", "broken"):
        _put_record(platform, tid, "docker-local", service_host=f"motet-seat-{tid}", service_port="6379")
    _put_record(platform, "asleep", "docker-local", state="stopped", service_host="motet-seat-asleep", service_port="6379")
    started: List[tuple] = []

    def _provision(tid: str, size_class: str = "") -> None:
        if tid == "broken":
            raise RuntimeError("no volume")
        started.append((tid, size_class))

    monkeypatch.setattr(tv, "provision_tenant_valkey", _provision)
    report = tv.restart_lost([valkey_seat_id("up")])
    # The one running stays, the asleep one sleeps on; the lost and the unrecorded start at their class.
    assert started == [("gone", "small"), ("unrecorded", "small")]
    assert report["restarted"] == ["gone", "unrecorded"] and list(report["errors"]) == ["broken"]
    # A backend that cannot say what runs restarts only the unrecorded.
    started.clear()
    assert tv.restart_lost(None)["restarted"] == ["unrecorded"]
    # Limited to some tenants, it leaves the others.
    started.clear()
    assert tv.restart_lost([valkey_seat_id("up")], ["Gone", "up"])["restarted"] == ["gone"]
    # At boot it asks the seat backend; a backend that fails is logged, never raised.
    started.clear()
    backend = type("B", (), {"running_seat_ids": lambda self: [valkey_seat_id(t) for t in ("up", "gone", "broken")]})()
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: type("L", (), {"_backend": backend})())
    assert tv.restart_lost_here()["restarted"] == ["unrecorded"]

    def _no_service() -> None:
        raise RuntimeError("no lifecycle service")

    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", _no_service)
    assert tv.restart_lost_here() == {"restarted": [], "errors": {"": "RuntimeError: no lifecycle service"}}
    # A test stack maps no one.
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", "redis://redis-tenant:6379/1")
    assert tv.restart_lost([]) == {"restarted": [], "errors": {}}


def test_the_maps_platform_client_takes_the_stacks_tls_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local Compose's platform Valkey is behind a self-signed TLS proxy: the map's own client must accept it."""
    import ssl

    from motet.core.distributed.redis_manager import redis_ssl_params

    monkeypatch.setenv("MOTET_REDIS_SSL_CERT_REQS", "none")
    assert redis_ssl_params("rediss://redis-tls:6380/1") == {"ssl_cert_reqs": ssl.CERT_NONE, "ssl_check_hostname": False}
    assert redis_ssl_params("redis://valkey:6379/0") == {}
    monkeypatch.setenv("MOTET_REDIS_URL", "rediss://redis-tls:6380/1")
    tv._CLIENT.clear()
    try:
        kwargs = tv._platform().connection_pool.connection_kwargs
        assert kwargs["ssl_cert_reqs"] == ssl.CERT_NONE and kwargs["ssl_check_hostname"] is False
    finally:
        tv._CLIENT.clear()

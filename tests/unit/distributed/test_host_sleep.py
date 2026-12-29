"""
Motet - Host sleep tests: the tenants that own named seats are put to sleep, blanks discarded

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``sleep_seats`` sleeps each tenant that owns one of the named seats
    once, discards a blank, leaves an id no record names alone, and names
    every seat that still runs with why. ``sleep_tenant`` releases every
    seat of a tenant and puts its Valkey to sleep under one hold of the
    seat lock, and counts a Valkey that stays up as an error.

Dependencies:
    - motet.core.distributed.seats.host_sleep, motet.core.distributed.tenant_idle: what is tested
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_host_sleep.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from motet.core.distributed import tenant_idle
from motet.core.distributed.seats import host_sleep
from motet.core.distributed.seats import tenant as tenant_mod
from motet.core.distributed.seats.roles import valkey_seat_id
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry

pytestmark = pytest.mark.unit


@pytest.fixture
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.upsert_host(SeatHost(host_id="h1", agent_url="http://h1:9400"))
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _fakes(monkeypatch: pytest.MonkeyPatch, slept: List[str], discarded: List[str], *, errors: Dict[str, Dict[str, str]] = {},
           raises: Dict[str, str] = {}, blank_ok: bool = True) -> None:
    def fake_sleep(tenant_id: str, *, reason: str, wait_seconds: float = 60.0, past_keep_awake: bool = False) -> Dict[str, Any]:
        assert past_keep_awake is True  # the restart would end a Valkey its plan keeps awake
        slept.append(tenant_id)
        if tenant_id in raises:
            raise RuntimeError(raises[tenant_id])
        return {"tenant_id": tenant_id, "errors": dict(errors.get(tenant_id, {})), "kept_awake": tenant_id == "beta"}

    def fake_discard(seat_id: str) -> Dict[str, Any]:
        discarded.append(seat_id)
        return {"success": True} if blank_ok else {"success": False, "error": "agent unreachable"}

    monkeypatch.setattr(tenant_idle, "sleep_tenant", fake_sleep)
    monkeypatch.setattr(tenant_mod, "discard_worker_seat", fake_discard)


def test_each_owning_tenant_sleeps_once_and_blanks_are_discarded(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    registry.record_start("core_a1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="h1")
    registry.record_start("core_b1", role="worker", tenant_id="beta", host_id="h1")
    registry.record_start("core_blank", role="worker", tenant_id="", host_id="h1")
    slept: List[str] = []
    discarded: List[str] = []
    _fakes(monkeypatch, slept, discarded)
    report = host_sleep.sleep_seats(["core_a1", "valkey_acme", "core_b1", "core_blank", "core_gone", "core_a1"])
    assert slept == ["acme", "beta"] and discarded == ["core_blank"]
    assert report == {
        "tenants": {"acme": {"seats": ["core_a1", "valkey_acme"], "errors": {}}, "beta": {"seats": ["core_b1"], "errors": {}}},
        "blanks": {"core_blank": "discarded"}, "unknown": ["core_gone"], "errors": {}, "wake_after": ["beta"],
    }


def test_what_still_runs_is_named_with_why(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    registry.record_start("core_a1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("core_b1", role="worker", tenant_id="beta", host_id="h1")
    registry.record_start("core_blank", role="worker", tenant_id="", host_id="h1")
    _fakes(monkeypatch, [], [], errors={"acme": {"valkey_acme": "its Valkey did not sleep: busy at its gateway"}},
           raises={"beta": "seat lock held"}, blank_ok=False)
    report = host_sleep.sleep_seats(["core_a1", "core_b1", "core_blank"])
    assert report["errors"] == {
        "valkey_acme": "its Valkey did not sleep: busy at its gateway",
        "core_b1": "tenant beta was not slept: seat lock held",
        "core_blank": "agent unreachable",
    }
    assert report["blanks"] == {"core_blank": "agent unreachable"}


def test_the_command_prints_its_report_and_exits_1_when_a_seat_still_runs(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
                                                                         capsys: pytest.CaptureFixture) -> None:
    registry.record_start("core_a1", role="worker", tenant_id="acme", host_id="h1")
    _fakes(monkeypatch, [], [])
    assert host_sleep.main(["core_a1"]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith(host_sleep.STATUS_MARKER + " ")][-1]
    assert json.loads(line.split(" ", 1)[1])["tenants"] == {"acme": {"seats": ["core_a1"], "errors": {}}}
    _fakes(monkeypatch, [], [], raises={"acme": "seat lock held"})
    assert host_sleep.main(["core_a1"]) == 1
    assert host_sleep.main([]) == 2 and host_sleep.main(["--all"]) == 2 and host_sleep.main(["--wake"]) == 2


def test_wake_starts_each_named_tenants_valkey_and_says_which_did_not(monkeypatch: pytest.MonkeyPatch,
                                                                     capsys: pytest.CaptureFixture) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    causes: List[str] = []

    def fake_wake(tenant_id: str) -> Dict[str, Any]:
        causes.append(tenant_valkey_sleep.current_wake_cause())
        if tenant_id == "beta":
            raise RuntimeError("no room on its host")
        return {"tenant_id": tenant_id, "seat_id": f"valkey_{tenant_id}", "host_id": "h1", "seconds": 1.5, "cause": causes[-1]}

    monkeypatch.setattr(tenant_valkey_sleep, "wake", fake_wake)
    assert host_sleep.wake_tenants(["operator", "beta", "operator"]) == {
        "woken": {"operator": {"seat_id": "valkey_operator", "host_id": "h1", "seconds": 1.5}},
        "errors": {"beta": "no room on its host"},
    }
    assert causes == ["seat host restarted", "seat host restarted"]
    assert host_sleep.main(["--wake", "operator"]) == 0 and host_sleep.main(["--wake", "beta"]) == 1
    assert '"woken": {"operator"' in capsys.readouterr().out


def test_sleep_tenant_releases_every_seat_then_its_valkey_under_one_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Any] = []

    def fake_release_and_run(tenant_id: str, work: Any, *, reason: str, wait_seconds: float = 60.0, ttl_seconds: int = 900,
                             **kw: Any) -> Any:
        calls.append(("release", tenant_id, reason, ttl_seconds))
        return {"workers": {"released": ["core_a1"], "errors": {"core_a2": "drain failed"}}}, work()

    answers = iter([{"status": "asleep"}, {"status": "up", "reason": "busy at its gateway"}, None])
    monkeypatch.setattr(tenant_idle, "release_and_run", fake_release_and_run)
    monkeypatch.setattr(tenant_idle, "_sleep_valkey_for_move",
                        lambda tid, backend, past_keep_awake=False: calls.append(("valkey", tid, past_keep_awake)) or next(answers))
    kept = {"valkey_keep_awake": False}

    def get_domain(self: Any, tid: str) -> Any:
        # The projection lives in the tenant's Valkey, which may sleep already while a kept-awake workspace runs.
        raise RuntimeError("ASLEEP tenant 'acme''s Valkey is asleep")

    registry_class = "motet.core.tenancy.tenant_domains.TenantDomainRegistry"
    monkeypatch.setattr(f"{registry_class}.get_domain", get_domain)
    monkeypatch.setattr(f"{registry_class}.stored_domains", lambda self, tids: {tid: type("D", (), kept)() for tid in tids})
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: type("L", (), {"_backend": object()})())

    slept = tenant_idle.sleep_tenant("acme", reason="seat host restart")
    assert calls == [("release", "acme", "seat host restart", 960), ("valkey", "acme", False)]
    assert slept["errors"] == {"core_a2": "drain failed"} and slept["valkey"] == {"status": "asleep"}
    assert slept["kept_awake"] is False
    # A Valkey that stays up is a seat still running.
    stayed = tenant_idle.sleep_tenant("acme", reason="seat host restart")
    assert stayed["errors"][valkey_seat_id("acme")] == "its Valkey did not sleep: busy at its gateway"
    # No Valkey record, or one already asleep: nothing more to name.
    kept["valkey_keep_awake"] = True
    last = tenant_idle.sleep_tenant("acme", reason="seat host restart", past_keep_awake=True)
    assert valkey_seat_id("acme") not in last["errors"] and last["kept_awake"] is True and calls[-1] == ("valkey", "acme", True)

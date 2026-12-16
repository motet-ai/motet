"""
Motet - Keeping a workspace awake: the record, the mark, the hold and the organization's setting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A person keeps one workspace running: a start writes its Audit row,
    then the record in the tenant's Valkey and the platform's mark, held to
    the organization's cap; one past the cap, with the setting off or with
    no program running is refused with the cause. The hold the seat took is
    kept beside it with its origin (never a value), and a later hold with
    nothing to renew clears it. A stop drops both and writes its row; one
    past its end, or left with no mark, is inert. The idle pass's ``sweep``
    ends a keep-awake whose workspace's last call ran no program, and one
    that reached its end time (``end_lapsed``, also with the tenant's
    Valkey asleep). Every ending goes through ``stop``, which keeps how it
    ended for the chat's end-of-job line, by reason; a new start clears
    it. The domain record keeps the organization's setting, which its
    admin sets through the API with an Audit row.

Dependencies:
    - motet.core.distributed.seats.keep_awake: the module under test
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore, for the mark
    - motet.core.distributed.seats.workspace_usage: the reports a start and the sweep read
    - motet.core.execution.workspace_entries: HoldOrigin, read back from the record
    - motet.core.tenancy.tenant_domains: the setting on a TenantDomainRecord
    - tests.fixtures.memory_redis: the tenant's Valkey

Usage:
    pytest tests/unit/distributed/test_keep_awake.py -q

Notes:
    - ``record_api_action`` is replaced by a list, so a test sees each Audit row and can make one fail.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.distributed.seats import keep_awake, workspace_usage
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.execution.workspace_entries import HoldOrigin, _Wanted
from motet.core.tenancy.tenant_domains import (
    TenantDomainRecord,
    TenantDomainRegistry,
    TenantDomainValidationError,
    effective_keep_awake_cap_seconds,
)
from motet.core.types import Principal
from motet_sdk.entry_rules import ProxyPart
from tests.fixtures.memory_redis import MemoryRedis

SEAT = "workspace_72e83b45c66f"


@pytest.fixture()
def valkey(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(keep_awake, "_client", lambda: redis)
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    return redis


@pytest.fixture()
def registry() -> Iterator[SeatRegistry]:
    reg = SeatRegistry(MemorySeatStore())
    reg.record_start(SEAT, role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1",
                     fields={"conversation_id": "c1", "bundle_id": "", "skill_name": "", "volume_id": "v"})
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


class _Domain:
    """acme's domain record, which a test changes with ``set``."""

    def __init__(self) -> None:
        self.record = TenantDomainRecord(tenant_id="acme", status="ready")

    def set(self, **changes: Any) -> None:
        from dataclasses import replace

        self.record = replace(self.record, **changes)


@pytest.fixture()
def domain(monkeypatch: pytest.MonkeyPatch) -> _Domain:
    holder = _Domain()
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain", lambda _tid: holder.record)
    return holder


@pytest.fixture()
def audit(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []

    def _record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        if rows and rows[-1] == "fail":
            raise RuntimeError("audit down")
        rows.append({**envelope, "strict": strict})

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
    return rows


def _running(*names: str, at: float = 0.0) -> None:
    workspace_usage.note_usage("acme", SEAT, {"used_bytes": 1, "total_bytes": 2}, running=list(names),
                               now=at or time.time())


def _origin() -> HoldOrigin:
    part = ProxyPart.from_dict({"entry": "google", "hosts": ["www.googleapis.com"], "rules": [
        {"host": "www.googleapis.com", "header": "Authorization", "format": {"scheme": "Bearer"}}]})
    return HoldOrigin(tenant_id="acme", person="ada", project="default", consumer="conversation:c1",
                      workspace="c1", wanted=(_Wanted(name="google", entry="google", part=part, access="read"),),
                      fire=("", ""), conversation_id="c1", workspace_id="", skill=False, task_id="t1",
                      command_id="cmd1")


def test_a_start_writes_its_audit_row_then_the_record_and_the_mark(valkey, registry, domain, audit) -> None:
    _running("train")
    now = time.time()
    kept = keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="4h", now=now)
    assert (kept.approved_by, kept.conversation_id, kept.choice) == ("ada", "c1", "4h")
    assert kept.ends_at == pytest.approx(now + 4 * 3600)
    assert registry.kept_awake_until([SEAT]) == {SEAT: pytest.approx(now + 4 * 3600)}
    assert keep_awake.get("acme", SEAT) == kept
    (row,) = audit
    assert (row["command_type"], row["principal_id"], row["strict"]) == (keep_awake.STARTED, "ada", True)
    assert SEAT in row["detail"] and "4 hours" in row["detail"]


def test_each_choice_is_held_to_the_cap_and_a_duration_past_it_is_refused(valkey, registry, domain, audit) -> None:
    _running("train")
    domain.set(keep_awake_cap_hours=2)
    now = time.time()
    assert keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="8h",
                            now=now).ends_at == pytest.approx(now + 2 * 3600)
    assert keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="until_finished",
                            now=now).ends_at == pytest.approx(now + 2 * 3600)
    assert keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", duration_s=3600,
                            now=now).choice == "3600s"
    with pytest.raises(keep_awake.KeepAwakeRefused, match="at most 2 hours") as refused:
        keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", duration_s=3 * 3600, now=now)
    assert refused.value.why == "cap"
    with pytest.raises(keep_awake.KeepAwakeRefused) as refused:
        keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="forever", now=now)
    assert refused.value.why == "choice"


def test_the_cap_defaults_to_eight_hours_and_never_passes_a_day() -> None:
    assert effective_keep_awake_cap_seconds(None) == 8 * 3600
    assert effective_keep_awake_cap_seconds(TenantDomainRecord(tenant_id="acme", keep_awake_cap_hours=12)) == 12 * 3600
    assert effective_keep_awake_cap_seconds(TenantDomainRecord(tenant_id="acme", keep_awake_cap_hours=99)) == 24 * 3600


def test_a_start_is_refused_with_the_setting_off_or_no_program_running(valkey, registry, domain, audit) -> None:
    with pytest.raises(keep_awake.KeepAwakeRefused, match="Nothing is running") as refused:
        keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert refused.value.why == "idle"
    _running()  # its last call said no program runs
    with pytest.raises(keep_awake.KeepAwakeRefused, match="Nothing is running"):
        keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    _running("train")
    domain.set(keep_awake_enabled=False)
    with pytest.raises(keep_awake.KeepAwakeRefused, match="an admin can turn it on") as refused:
        keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert refused.value.why == "off"
    assert audit == [] and registry.kept_awake_until([SEAT]) == {}


def test_a_start_whose_audit_row_cannot_be_written_changes_nothing(valkey, registry, domain, audit) -> None:
    _running("train")
    audit.append("fail")  # type: ignore[arg-type]
    with pytest.raises(keep_awake.KeepAwakeUnrecorded):
        keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert registry.kept_awake_until([SEAT]) == {}
    assert valkey.hgetall(keep_awake.record_key("acme")) == {}


def test_the_hold_the_seat_took_is_kept_with_its_origin_and_never_a_value(valkey, registry, domain, audit) -> None:
    _running("train")
    keep_awake.note_hold("acme", SEAT, "hold-1", _origin())  # before the keep-awake: a start finds it
    kept = keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert kept.hold is not None and kept.hold.hold_id == "hold-1"
    assert kept.hold.hold_origin() == _origin()
    assert "value" not in str(valkey.hgetall(keep_awake.holds_key("acme")))
    keep_awake.note_hold("acme", SEAT, "hold-2", _origin())
    assert keep_awake.get("acme", SEAT).hold.hold_id == "hold-2"  # type: ignore[union-attr]
    keep_awake.note_hold("acme", SEAT, "hold-3", None)  # a hold with no sign-in to renew replaced it
    assert keep_awake.get("acme", SEAT).hold is None  # type: ignore[union-attr]


def test_a_hold_origin_round_trips_through_json() -> None:
    import json

    origin = _origin()
    assert HoldOrigin.from_dict(json.loads(json.dumps(origin.as_dict()))) == origin
    with pytest.raises(ValueError):
        HoldOrigin.from_dict({"tenant_id": "acme"})


def test_a_stop_drops_the_record_and_the_mark_and_writes_its_row(valkey, registry, domain, audit) -> None:
    _running("train")
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert keep_awake.stop("acme", SEAT, by="ada", reason="stopped by its person", conversation_id="c1") is True
    assert keep_awake.get("acme", SEAT) is None and registry.kept_awake_until([SEAT]) == {}
    assert [row["command_type"] for row in audit] == [keep_awake.STARTED, keep_awake.STOPPED]
    assert keep_awake.stop("acme", SEAT, by="ada", reason="again") is False
    assert len(audit) == 2  # nothing in force: no row


def test_a_record_past_its_end_or_without_its_mark_is_inert_and_dropped(valkey, registry, domain, audit) -> None:
    _running("train")
    now = time.time()
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h", now=now)
    assert keep_awake.get("acme", SEAT, now=now + 3601) is None
    assert valkey.hget(keep_awake.record_key("acme"), SEAT) is None
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h", now=now)
    registry.end_keep_awake(SEAT)  # a discard drops the mark
    assert keep_awake.list_active("acme") == []
    assert valkey.hgetall(keep_awake.record_key("acme")) == {}


def test_the_sweep_ends_a_keep_awake_once_its_workspace_runs_no_program(valkey, registry, domain, audit) -> None:
    _running("train")
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="until_finished")
    assert keep_awake.sweep("acme", registry, [SEAT]) == []  # still running
    _running()  # a later call reported none
    assert keep_awake.sweep("acme", registry, [SEAT]) == [SEAT]
    assert registry.kept_awake_until([SEAT]) == {}
    assert audit[-1]["command_type"] == keep_awake.STOPPED and audit[-1]["strict"] is False
    assert audit[-1]["principal_id"] == "platform"


def test_ending_every_keep_awake_of_a_disabled_tenant(valkey, registry, domain, audit) -> None:
    _running("train")
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert keep_awake.end_all("acme", by="admin", reason="the organization was disabled") == [SEAT]
    assert registry.kept_awake_until([SEAT]) == {}
    assert keep_awake.endings([SEAT])[SEAT].kind == "organization"


# --- the end-of-job line: every ending goes through stop, which keeps how it ended for the chat ---


@pytest.mark.parametrize("reason, kind", [
    (keep_awake.FINISHED, "finished"),
    (keep_awake.NO_PROGRAM, "finished"),
    (keep_awake.BY_PERSON, "stopped_by_person"),
    (keep_awake.BY_ADMIN, "stopped_by_admin"),
    (keep_awake.TENANT_DISABLED, "organization"),
    ("something else", "stopped"),
])
def test_each_stop_keeps_how_it_ended_for_the_chat(valkey, registry, domain, audit, reason, kind) -> None:
    _running("train")
    now = time.time()
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="4h", now=now)
    assert keep_awake.stop("acme", SEAT, by="ada", reason=reason, now=now + 60) is True
    ending = keep_awake.endings([SEAT])[SEAT]
    assert (ending.kind, ending.conversation_id, ending.choice) == (kind, "c1", "4h")
    assert ending.ended_at == pytest.approx(now + 60)
    assert audit[-1]["detail"] == f"{SEAT}: {reason}" and audit[-1]["conversation_id"] == "c1"


def test_nothing_in_force_leaves_no_line_and_a_new_start_clears_the_last_one(valkey, registry, domain, audit) -> None:
    assert keep_awake.stop("acme", SEAT, by="ada", reason=keep_awake.BY_PERSON) is False
    assert keep_awake.endings([SEAT]) == {}
    _running("train")
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    keep_awake.stop("acme", SEAT, by="ada", reason=keep_awake.BY_PERSON)
    assert SEAT in keep_awake.endings([SEAT])
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h")
    assert keep_awake.endings([SEAT]) == {}


def test_a_keep_awake_that_reaches_its_end_time_ends_through_stop_with_its_row_and_its_line(
        valkey, registry, domain, audit) -> None:
    _running("train")
    now = time.time()
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h", now=now)
    assert registry.kept_awake_until([SEAT], now=now + 3601) == {}  # not in force: the idle pass releases it
    assert keep_awake.end_lapsed("acme", registry, [SEAT], now=now + 3500) == []  # not yet
    assert keep_awake.sweep("acme", registry, [SEAT], now=now + 3700) == [SEAT]
    ending = keep_awake.endings([SEAT])[SEAT]
    assert ending.kind == "time_chosen" and ending.ended_at == pytest.approx(now + 3600)
    row = audit[-1]
    assert (row["command_type"], row["principal_id"], row["strict"]) == (keep_awake.STOPPED, "platform", False)
    assert row["detail"] == f"{SEAT}: {keep_awake.LAPSED}"
    assert keep_awake.end_lapsed("acme", registry, [SEAT], now=now + 3800) == []  # ended once


def test_until_it_finishes_at_the_cap_reads_as_the_organizations_limit_even_when_the_person_stops_it_late(
        valkey, registry, domain, audit) -> None:
    _running("train")
    domain.set(keep_awake_cap_hours=2)
    now = time.time()
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="until_finished", now=now)
    # The person stops it after it reached its end, before the idle pass did: it ended at its end time.
    keep_awake.stop("acme", SEAT, by="ada", reason=keep_awake.BY_PERSON, now=now + 3 * 3600)
    ending = keep_awake.endings([SEAT])[SEAT]
    assert ending.kind == "cap_reached" and ending.ended_at == pytest.approx(now + 2 * 3600)


def test_a_lapse_while_the_tenants_valkey_sleeps_reads_and_writes_the_platform_only(
        valkey, registry, domain, audit, monkeypatch) -> None:
    _running("train")
    now = time.time()
    keep_awake.start("acme", SEAT, conversation_id="c1", principal_id="ada", choice="1h", now=now)

    def _asleep() -> Any:
        raise AssertionError("the tenant's Valkey sleeps")

    monkeypatch.setattr(keep_awake, "_client", _asleep)
    assert keep_awake.end_lapsed("acme", registry, [SEAT], now=now + 3700, tenant_valkey=False) == [SEAT]
    assert keep_awake.endings([SEAT])[SEAT].conversation_id == "c1"  # from the platform's mark
    assert registry.keep_awake_marks([SEAT]) == {}


def test_a_mark_is_json_and_anything_else_is_no_mark() -> None:
    from motet.core.distributed.seats import registry as seat_registry

    reg = SeatRegistry(MemorySeatStore())
    reg.store.set(seat_registry._key("keep_awake", SEAT), "123.0", ttl_seconds=60)  # not a mark
    assert reg.keep_awake_marks([SEAT]) == {}
    reg.keep_awake(SEAT, time.time() + 60, conversation_id="c1", choice="1h")
    assert reg.keep_awake_marks([SEAT])[SEAT]["choice"] == "1h"


def test_the_setting_persists_and_its_admin_sets_it_with_an_audit_row(monkeypatch, audit) -> None:
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    domains = TenantDomainRegistry(redis_client=MemoryRedis())
    domains.upsert_domain(tenant_id="acme")
    assert domains.get_domain("acme").keep_awake_enabled is True  # on by default
    assert domains.set_keep_awake("acme", enabled=False, cap_hours=4).keep_awake_enabled is False
    assert domains.upsert_domain(tenant_id="acme").keep_awake_cap_hours == 4  # a re-provision keeps it
    with pytest.raises(TenantDomainValidationError, match="between 1 and 24 hours"):
        domains.set_keep_awake("acme", enabled=True, cap_hours=25)
    monkeypatch.setattr(tenants, "_domain_registry", lambda: domains)
    client = TestClient(app)
    try:
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="ada", roles=["tenant-admin"], tenant_id="acme")
        answer = client.put("/api/v1/tenants/acme/keep-awake", json={"enabled": True, "cap_hours": 12})
        assert answer.status_code == 200, answer.text
        assert (answer.json()["keep_awake_enabled"], answer.json()["keep_awake_cap_hours"]) == (True, 12)
        assert audit[-1]["command_type"] == "api.keep_awake_set" and audit[-1]["detail"] == "on, at most 12 hours"
        assert client.put("/api/v1/tenants/acme/keep-awake", json={"enabled": True, "cap_hours": 25}).status_code == 422
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="bo", roles=["user"], tenant_id="acme")
        assert client.put("/api/v1/tenants/acme/keep-awake", json={"enabled": False}).status_code == 403
    finally:
        app.dependency_overrides.pop(get_authenticated_principal, None)

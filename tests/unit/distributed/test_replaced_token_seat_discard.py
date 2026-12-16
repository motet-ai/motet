"""
Motet - Idle pass tests: an MCP server seat whose person replaced their token is discarded

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server that acts as a person keeps the token it was started
    with, in its environment and in its seat's snapshot. The platform's
    ensure keeps the revision of that token on the seat's record, and the
    idle pass reads the token's row for each such seat that nothing
    else discards, once an interval (two hours) by a time it keeps on
    the record: a seat whose person saved another token since goes,
    with its snapshot (verdict ``replaced``). These tests cover the
    verdict, the pass (what it reads and when, what it keeps, what it
    logs, its limit of rows a pass), the record's fields and the ensure
    that writes the revision.

Dependencies:
    - motet.core.distributed.tenant_idle: stream_link_seat_verdict, sweep_stream_link_seats
    - motet.core.distributed.seats.registry: SeatRegistry.set_fields on a memory store
    - motet.core.distributed.seats.tenant: ensure_mcp_server_seat
    - motet.core.security.lockbox: Lockbox.state, replaced here by a recorded answer

Usage:
    pytest tests/unit/distributed/test_replaced_token_seat_discard.py -q
"""

from __future__ import annotations

import time
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest
from structlog.testing import capture_logs

from motet.core.distributed import tenant_idle as ti
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.roles import (
    MCP_ENTRY_REVISION_FIELD, mcp_server_entry_checked_at, mcp_server_entry_revision,
)
from motet.core.security.lockbox import EntryState

pytestmark = pytest.mark.unit

OLD, NEW = "0f" * 16, "a9" * 16
ADA = "8c0f6a2e-1111-4222-8333-444455556666"

# A server that acts as each caller with that person's token, and one that acts as no person.
PERSON_ENTRY = {"config": {"transport": "stdio", "command": "github-mcp", "exec_image": "img@sha256:" + "ab" * 32,
                           "bundle_version": "v1", "instance_timeout": 600, "visibility": "user",
                           "auth": {"type": "api_key", "env_var": "TOKEN", "entry": "github", "from": "person"}}}
SHARED_ENTRY = {"config": {"transport": "stdio", "command": "weather-mcp", "exec_image": "img@sha256:" + "cd" * 32,
                           "bundle_version": "v1", "instance_timeout": 600}}


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _record(**kw: Any) -> SimpleNamespace:
    base = dict(seat_id="mcp_1", tenant_id="acme", service_id="github", instance_key=f"github:acme:default:{ADA}",
                state="running", created_at=1000.0, run_started_at=1000.0, owner="", generation=1,
                fields={MCP_ENTRY_REVISION_FIELD: OLD})
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize("kwargs, record, verdict", [
    (dict(current_revision=NEW, last_used=1500.0), {}, "replaced"),
    (dict(current_revision=NEW, last_used=1500.0), {"state": "hibernated"}, "replaced"),   # its snapshot holds the token
    (dict(current_revision=OLD, last_used=1500.0), {}, ""),                                # the token it was started with
    (dict(current_revision="", last_used=1500.0), {}, ""),                                 # not read, or nothing to compare
    (dict(current_revision=NEW, last_used=1500.0), {"fields": {}}, ""),                    # a record with no revision
    (dict(current_revision=NEW, last_used=1100.0), {}, "replaced"),                        # discarded, not released as idle
    (dict(current_revision=OLD, last_used=1100.0), {}, "idle"),
    (dict(current_revision=NEW, use_allowed=False), {}, "revoked"),                        # the use switched off comes first
    (dict(current_revision=NEW, ended_at=1200.0), {}, "ended"),
])
def test_a_seat_whose_token_was_replaced_is_ended_as_replaced(kwargs, record, verdict) -> None:
    assert ti.stream_link_seat_verdict(_record(**record), now=1800.0, entry=PERSON_ENTRY, **kwargs) == verdict


class _Rows:
    """What ``Lockbox.state`` answers for each person, and every read asked of it."""

    def __init__(self) -> None:
        self.answers: Dict[str, Any] = {}
        self.reads: List[tuple] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "_Rows":
        rows = self

        async def _state(self: Any, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                         principal_id: Optional[str], consumer: str) -> EntryState:
            rows.reads.append((entry, tenant_id, project_id, principal_id, consumer))
            answer = rows.answers[str(principal_id)]
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr("motet.core.security.lockbox.Lockbox.state", _state)
        return self


def _sweep_wiring(monkeypatch: pytest.MonkeyPatch, *, asleep: frozenset = frozenset(),
                  facts: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Any]:
    from motet.core.distributed import tenant_valkey_sleep

    entries = {"github": PERSON_ENTRY, "weather": SHARED_ENTRY}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_service",
                        lambda tenant, service: entries.get(service))
    monkeypatch.setattr(ti, "_link_seat_facts",
                        lambda record, entry, client: dict((facts or {}).get(record.seat_id) or {"last_used": 10 ** 12}))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: object())
    monkeypatch.setattr(tenant_valkey_sleep, "sleep_enabled", lambda: True)
    monkeypatch.setattr(tenant_valkey_sleep, "valkey_asleep", lambda tenant: tenant in asleep)
    acts: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.seats.tenant.release_mcp_server_seat",
                        lambda **kw: acts.append(("release", kw["seat_id"])) or {"success": True})
    monkeypatch.setattr(ti, "discard_mcp_server_seat",
                        lambda **kw: acts.append(("discard", kw["seat_id"])) or {"success": True})
    return acts


def _seat(registry: SeatRegistry, seat_id: str, *, person: str = ADA, service: str = "github", tenant: str = "acme",
          revision: str = OLD) -> None:
    key = f"{service}:{tenant}:default:{person}" if service == "github" else f"{service}:{tenant}"
    registry.record_start(seat_id, role="mcp_server", tenant_id=tenant, host_id="h", instance_key=key,
                          service_id=service, fields={"warm": "true"})
    if revision:
        registry.set_fields(seat_id, {MCP_ENTRY_REVISION_FIELD: revision})


def test_the_pass_discards_the_seat_of_a_replaced_token_and_keeps_the_others(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    rows = _Rows().install(monkeypatch)
    rows.answers = {
        "ada": EntryState(state="connected", kind="token", revision=NEW),           # saved another token since
        "bob": EntryState(state="connected", kind="token", revision=OLD),           # the one his server holds
        "cy": EntryState(state="needs_reconnect", kind="token", revision=OLD),      # dead at the provider, not replaced
        "dee": EntryState(state="connected", kind="sign_in", revision=NEW),         # a sign-in is not compared
        "eve": EntryState(state="needs_connection"),                                # no entry: nothing to compare
        "fay": RuntimeError("vault unreachable"),                                   # unread: kept for a later pass
    }
    for person in rows.answers:
        _seat(registry, f"mcp_{person}", person=person)
    _seat(registry, "mcp_before", person="gil", revision="")                       # started before the field was kept
    _seat(registry, "mcp_shared", service="weather", revision=OLD)                 # acts as no person
    _seat(registry, "mcp_asleep", person="hal", tenant="globex")
    _seat(registry, "mcp_revoked", person="ivy")
    acts = _sweep_wiring(monkeypatch, asleep=frozenset({"globex"}),
                         facts={"mcp_revoked": {"use_allowed": False}})

    with capture_logs() as logs:
        report = ti.sweep_stream_link_seats(now=time.time())

    assert sorted(acts) == [("discard", "mcp_ada"), ("discard", "mcp_revoked")]
    assert report["reasons"] == {"mcp_ada": "replaced", "mcp_revoked": "revoked"}
    assert report["errors"] == {}  # an entry that cannot be read never fails the pass
    # One read for each person's seat that carries a revision and that nothing else discards: none for a
    # seat with no revision, a server that acts as no person, a sleeping organization or a seat already going.
    assert sorted(read[3] for read in rows.reads) == ["ada", "bob", "cy", "dee", "eve", "fay"]
    assert set(rows.reads) >= {("github", "acme", "default", "ada", "mcp:github")}
    unread = [line for line in logs if line["event"] == "mcp_link_seat_entry_unread"]
    assert [(line["seat_id"], line["log_level"]) for line in unread] == [("mcp_fay", "warning")]
    assert OLD not in str(logs) and NEW not in str(logs)  # a revision is never logged


def test_a_replaced_token_discards_an_idle_seat_instead_of_releasing_it(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    rows = _Rows().install(monkeypatch)
    rows.answers = {"ada": EntryState(state="connected", kind="token", revision=NEW),
                    "bob": EntryState(state="connected", kind="token", revision=OLD)}
    _seat(registry, "mcp_ada", person="ada")
    _seat(registry, "mcp_bob", person="bob")
    acts = _sweep_wiring(monkeypatch, facts={"mcp_ada": {"last_used": 0.0}, "mcp_bob": {"last_used": 0.0}})

    report = ti.sweep_stream_link_seats(now=time.time() + 10 ** 6)

    assert sorted(acts) == [("discard", "mcp_ada"), ("release", "mcp_bob")]
    assert report["reasons"] == {"mcp_ada": "replaced", "mcp_bob": "idle"}


def test_a_hibernated_seat_is_read_for_too(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """The gap this closes: a released seat's snapshot holds the old token until the seat is discarded."""
    rows = _Rows().install(monkeypatch)
    rows.answers = {"ada": EntryState(state="connected", kind="token", revision=NEW)}
    _seat(registry, "mcp_ada", person="ada")
    registry.record_release("mcp_ada", "hibernated", snapshot_id="mcp-server-github-i-1")
    assert mcp_server_entry_revision(registry.get("mcp_ada")) == OLD  # the release keeps the field
    acts = _sweep_wiring(monkeypatch)

    report = ti.sweep_stream_link_seats(now=time.time())

    assert acts == [("discard", "mcp_ada")] and report["reasons"] == {"mcp_ada": "replaced"}


def test_a_seat_is_read_for_once_an_interval_not_once_a_pass(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    rows = _Rows().install(monkeypatch)
    rows.answers = {"bob": EntryState(state="connected", kind="token", revision=OLD)}
    _seat(registry, "mcp_bob", person="bob")
    acts = _sweep_wiring(monkeypatch)
    start = 1_800_000_000.0
    interval = ti.mcp_server_entry_check_interval_seconds()
    assert interval == 2 * 3600  # two hours unless the setting says otherwise

    ti.sweep_stream_link_seats(now=start)                    # never read for: due at once
    assert len(rows.reads) == 1
    assert mcp_server_entry_checked_at(registry.get("mcp_bob")) == start
    for minute in range(1, 6):                               # the passes of the next minutes read nothing
        ti.sweep_stream_link_seats(now=start + 60 * minute)
    ti.sweep_stream_link_seats(now=start + interval - 1)
    assert len(rows.reads) == 1

    rows.answers["bob"] = EntryState(state="connected", kind="token", revision=NEW)  # replaced meanwhile
    report = ti.sweep_stream_link_seats(now=start + interval)
    assert len(rows.reads) == 2
    assert acts == [("discard", "mcp_bob")] and report["reasons"] == {"mcp_bob": "replaced"}


def test_a_seat_left_unread_through_a_long_sleep_is_due_at_the_first_pass_awake(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    rows = _Rows().install(monkeypatch)
    rows.answers = {"ada": EntryState(state="connected", kind="token", revision=OLD)}
    _seat(registry, "mcp_ada", person="ada")
    acts = _sweep_wiring(monkeypatch)
    start = 1_800_000_000.0
    ti.sweep_stream_link_seats(now=start)
    assert len(rows.reads) == 1

    monkeypatch.setattr(tenant_valkey_sleep, "valkey_asleep", lambda tenant: True)
    rows.answers["ada"] = EntryState(state="connected", kind="token", revision=NEW)  # replaced while it slept
    ti.sweep_stream_link_seats(now=start + 86400)
    assert len(rows.reads) == 1 and acts == []                # a sleeping organization is not read

    monkeypatch.setattr(tenant_valkey_sleep, "valkey_asleep", lambda tenant: False)
    report = ti.sweep_stream_link_seats(now=start + 86400 + 60)
    assert acts == [("discard", "mcp_ada")] and report["reasons"] == {"mcp_ada": "replaced"}


def test_a_row_that_cannot_be_read_is_read_again_next_pass(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    rows = _Rows().install(monkeypatch)
    rows.answers = {"fay": RuntimeError("vault unreachable")}
    _seat(registry, "mcp_fay", person="fay")
    acts = _sweep_wiring(monkeypatch)
    start = 1_800_000_000.0

    ti.sweep_stream_link_seats(now=start)
    assert mcp_server_entry_checked_at(registry.get("mcp_fay")) == 0.0  # no read, so no time is kept
    rows.answers["fay"] = EntryState(state="connected", kind="token", revision=NEW)
    report = ti.sweep_stream_link_seats(now=start + 60)

    assert len(rows.reads) == 2
    assert acts == [("discard", "mcp_fay")] and report["reasons"] == {"mcp_fay": "replaced"}


def test_a_pass_reads_no_more_rows_than_its_limit(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    rows = _Rows().install(monkeypatch)
    people = ["ada", "bob", "cy", "dee", "eve"]
    rows.answers = {person: EntryState(state="connected", kind="token", revision=OLD) for person in people}
    for person in people:
        _seat(registry, f"mcp_{person}", person=person)
    _sweep_wiring(monkeypatch)
    monkeypatch.setattr(ti, "ENTRY_CHECKS_PER_PASS", 2)
    start = 1_800_000_000.0

    ti.sweep_stream_link_seats(now=start)
    assert len(rows.reads) == 2                               # the rest stay due
    ti.sweep_stream_link_seats(now=start + 60)
    ti.sweep_stream_link_seats(now=start + 120)
    assert sorted(read[3] for read in rows.reads) == people   # each read once, over three passes
    ti.sweep_stream_link_seats(now=start + 180)
    assert len(rows.reads) == 5


def test_an_interval_of_zero_reads_every_pass(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    rows = _Rows().install(monkeypatch)
    rows.answers = {"bob": EntryState(state="connected", kind="token", revision=OLD)}
    _seat(registry, "mcp_bob", person="bob")
    _sweep_wiring(monkeypatch)
    monkeypatch.setenv("MOTET_MCP_SERVER_ENTRY_CHECK_INTERVAL_S", "0")

    for minute in range(3):
        ti.sweep_stream_link_seats(now=1_800_000_000.0 + 60 * minute)

    assert len(rows.reads) == 3


def test_set_fields_replaces_what_a_record_held(registry: SeatRegistry) -> None:
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h", instance_key="github:acme",
                          fields={"warm": "true", MCP_ENTRY_REVISION_FIELD: OLD})

    after = registry.set_fields("mcp_1", {MCP_ENTRY_REVISION_FIELD: NEW, "bundle_disk": ""})

    assert after is not None and after.fields == {"warm": "true", MCP_ENTRY_REVISION_FIELD: NEW}  # "" is skipped
    assert mcp_server_entry_revision(registry.get("mcp_1")) == NEW
    updated_at = registry.get("mcp_1").updated_at
    registry.set_fields("mcp_1", {MCP_ENTRY_REVISION_FIELD: NEW})  # the same value writes nothing
    assert registry.get("mcp_1").updated_at == updated_at
    assert registry.set_fields("mcp_unknown", {MCP_ENTRY_REVISION_FIELD: NEW}) is None


class _Backend:
    """A backend whose start writes the seat's record, as the Docker and Firecracker backends do."""

    def __init__(self, registry: SeatRegistry) -> None:
        self.registry = registry

    def seat_capabilities(self, seat_id: str) -> frozenset:
        return frozenset()

    def start_seat(self, start: Any) -> Dict[str, Any]:
        self.registry.record_start(start.seat_id, role="mcp_server", tenant_id=start.tenant_id, host_id="h",
                                   instance_key=start.option("instance_key"), service_id=start.option("service_id"),
                                   fields={"warm": "true"})
        return {"success": True, "snapshot_id": "", "link": {"secret": "s"}}


@pytest.fixture()
def ensure(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch):
    from motet.core.distributed.seats import tenant as seats

    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: SimpleNamespace(_backend=_Backend(registry)))
    monkeypatch.setattr("motet.core.mcp.server_control.refuse_disabled", lambda tid, sid: None)
    monkeypatch.setattr(seats, "mcp_server_version", lambda **kw: seats.McpServerVersion("disk", "small", "img"))
    monkeypatch.setattr(seats, "_acquire_one_seat_lock", lambda sid, ttl: Mock())
    monkeypatch.setattr("motet.core.distributed.seats.seat_budget.budget_claim", lambda *a, **k: nullcontext())
    monkeypatch.setattr(seats, "start_gated", lambda b, start: b.start_seat(start))
    monkeypatch.setattr(seats, "_discard_released_seat_of_another_class", lambda *a, **k: None)

    def _ensure(revision: str = "") -> Dict[str, Any]:
        return seats.ensure_mcp_server_seat(service_id="github", instance_key=f"github:acme:default:{ADA}",
                                            tenant_id="acme", bundle_version="1.0.0", entry_revision=revision)

    return _ensure


def test_the_ensure_keeps_the_entrys_revision_on_the_seats_record(ensure, registry: SeatRegistry) -> None:
    seat_id = ensure(OLD)["seat_id"]
    assert mcp_server_entry_revision(registry.get(seat_id)) == OLD

    ensure(NEW)  # the call after a replaced token: the seat is about to replace its server in place
    assert mcp_server_entry_revision(registry.get(seat_id)) == NEW
    assert registry.get(seat_id).fields["warm"] == "true"  # what the start recorded is kept


def test_an_ensure_that_names_no_revision_writes_none(ensure, registry: SeatRegistry) -> None:
    seat_id = ensure()["seat_id"]
    assert mcp_server_entry_revision(registry.get(seat_id)) == ""
    assert MCP_ENTRY_REVISION_FIELD not in registry.get(seat_id).fields


def test_a_record_that_cannot_be_written_does_not_fail_the_ensure(
    ensure, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _conflict(seat_id: str, fields: Dict[str, str]) -> None:
        raise RuntimeError("registry write lost")

    monkeypatch.setattr(registry, "set_fields", _conflict)
    with capture_logs() as logs:
        answer = ensure(NEW)

    assert answer["seat_id"] and answer["link"] == {"secret": "s"}
    (line,) = [entry for entry in logs if entry["event"] == "ensure_mcp_server_seat_entry_revision_not_recorded"]
    assert line["log_level"] == "warning" and NEW not in str(logs)


def test_the_ensure_command_carries_the_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import EnsureMcpServerSeatData

    seen: Dict[str, Any] = {}
    monkeypatch.setattr(tenancy, "require_platform_or_seat_of", lambda *a, **k: None)
    monkeypatch.setattr(tenancy, "require_tenant_enabled", lambda *a, **k: None)
    monkeypatch.setattr(tenancy, "_require_platform_worker", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.ensure_mcp_server_seat",
                        lambda **kw: seen.update(kw) or {"seat_id": "mcp_1"})
    data = EnsureMcpServerSeatData(service_id="github", instance_key="github:acme:default:ada", tenant_id="acme",
                                   bundle_publisher="operator", bundle_version="1.0.0", entry_revision=NEW)

    tenancy.ensure_mcp_server_seat.__wrapped__(data, SimpleNamespace(tenant_id="acme"))

    assert seen["entry_revision"] == NEW
    plain = EnsureMcpServerSeatData(service_id="weather", instance_key="weather:acme", tenant_id="acme",
                                    bundle_publisher="operator", bundle_version="1.0.0")
    assert plain.entry_revision == ""  # a server that acts as no person names none

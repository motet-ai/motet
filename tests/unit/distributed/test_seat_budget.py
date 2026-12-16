"""
Motet - Seat Budget Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An organization's seat budget (motet.core.distributed.seats.seat_budget):
    the plan (the domain's own, else its tier's, else 16 GiB) and the tenant
    admin's lower limit; what the tenant's seats hold (starting and running
    seats at their class, live claims, a seat counted once); a claim that
    does not fit is refused with the amounts, logged to the refusal stream
    and readable from text (``budget_notice``), a running seat passes when
    full, and a claim holds its memory until its block ends; the seats that
    always run (workers, media, broker, every tools package's
    seats, the Valkey at its class) and the refusal of an install or
    settings change that would take them past the budget, never of one that
    lowers them; and the three ensures that take a claim (an MCP server
    seat, a workspace, a package's extra bundle seat).

Dependencies:
    - pytest: test runner
    - motet.core.distributed.seats.registry: an in-memory seat registry
    - tests/fixtures/memory_redis.MemoryRedis and bundle_installs: a tenant's installs

Usage:
    pytest tests/unit/distributed/test_seat_budget.py -q

Notes:
    - The budget lock and the tenant's domain are fakes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import Mock

import pytest

from motet.core.distributed.seats import seat_budget as budget
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from tests.fixtures.memory_redis import MemoryRedis

DOMAINS: Dict[str, Any] = {}


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[SeatRegistry]:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    DOMAINS.clear()
    DOMAINS["acme"] = SimpleNamespace(tenant_id="acme", tier="standard", seat_budget_gib=0, seat_budget_limit_gib=0,
                                      desired_workers=1, media_seats=1)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain", lambda tid: DOMAINS.get(tid))
    monkeypatch.setattr(budget, "_acquire_budget_lock", lambda tid: Mock())
    monkeypatch.delenv(budget.ENV_BUDGET_BY_TIER, raising=False)
    yield reg
    set_seat_registry(None)


def _run(reg: SeatRegistry, seat_id: str, role: str, size_class: str = "", mem_mib: int = 0, **fields: str) -> None:
    reg.record_start(seat_id, role=role, tenant_id="acme", host_id="h1", size_class=size_class, mem_mib=mem_mib,
                     fields=dict(fields) or None)


def test_the_budget_is_the_plan_or_the_admins_lower_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(budget.ENV_BUDGET_BY_TIER, raising=False)
    standard = SimpleNamespace(tier="standard", seat_budget_gib=0, seat_budget_limit_gib=0)
    assert budget.effective_seat_budget_mib(standard) == 16 << 10
    assert budget.effective_seat_budget_mib(None) == 16 << 10
    monkeypatch.setenv(budget.ENV_BUDGET_BY_TIER, "standard=24,pro=64,bad=x")
    assert budget.effective_seat_budget_mib(standard) == 24 << 10
    assert budget.effective_seat_budget_mib(SimpleNamespace(tier="pro", seat_budget_gib=0)) == 64 << 10
    own = SimpleNamespace(tier="standard", seat_budget_gib=40, seat_budget_limit_gib=12)
    assert budget.seat_budget_plan_gib(own) == 40
    assert budget.effective_seat_budget_mib(own) == 12 << 10


def test_starting_and_running_seats_hold_their_class_and_released_ones_nothing(registry: SeatRegistry) -> None:
    _run(registry, "core_1", "worker")                       # no class on the record: its role's (large)
    _run(registry, "mcp_1", "mcp_server", "medium")
    _run(registry, "valkey_1", "valkey", "xsmall", 256)
    _run(registry, "mcp_2", "mcp_server", "small")
    registry.record_release("mcp_2", "hibernated", snapshot_id="s")
    registry.reserve("workspace_1", role="workspace", tenant_id="acme", host_id="h1")
    held = budget.held_seats("acme")
    assert {k: v["mib"] for k, v in held.items()} == {"core_1": 2048, "mcp_1": 1024, "valkey_1": 256, "workspace_1": 512}


def test_a_claim_that_does_not_fit_is_refused_with_the_amounts(registry: SeatRegistry) -> None:
    DOMAINS["acme"].seat_budget_gib = 4
    _run(registry, "core_1", "worker", "large")
    _run(registry, "bundle_1", "bundle", "medium")
    _run(registry, "valkey_1", "valkey", "medium")
    with pytest.raises(budget.SeatBudgetFull) as refused:
        with budget.budget_claim("acme", "mcp_9", role="mcp_server", size_class="small", what="playwright"):
            pytest.fail("a seat past the budget must not start")
    err = refused.value
    assert (err.held_mib, err.budget_mib, err.need_mib) == (4096, 4096, 512)
    text = str(err)
    assert text.startswith("seat_budget_full: ")
    assert "4 GiB of its 4 GiB seat budget (its Valkey has grown to medium, 1 GiB)" in text
    assert "an MCP server for playwright needs 512 MiB" in text
    assert budget.budget_notice(f"MCP service playwright could not be started: SeatBudgetFull: {text}").startswith(
        "This organization's running seats hold 4 GiB")
    assert budget.budget_notice("connection refused") is None
    nested = {"_error": True, "message": "The tool 'core.tool_call' failed.", "details": {"error": f"tool failed: {text}"}}
    assert budget.budget_notice(__import__("json").dumps(nested)).endswith("ask an admin to raise the seat budget")
    refusals = registry.store.streams[budget._refusals_key()]
    assert refusals[-1]["tenant_id"] == "acme" and refusals[-1]["role"] == "mcp_server"
    assert refusals[-1]["need_mib"] == "512" and refusals[-1]["valkey_class"] == "medium"


def test_a_running_seat_passes_when_the_budget_is_full(registry: SeatRegistry) -> None:
    DOMAINS["acme"].seat_budget_gib = 1
    _run(registry, "core_1", "worker", "large")
    _run(registry, "mcp_1", "mcp_server", "small")
    with budget.budget_claim("acme", "mcp_1", role="mcp_server", size_class="small"):
        pass


def test_a_claim_holds_its_memory_until_its_start_ends(registry: SeatRegistry) -> None:
    DOMAINS["acme"].seat_budget_gib = 3
    _run(registry, "core_1", "worker", "large")
    with budget.budget_claim("acme", "mcp_1", role="mcp_server", size_class="medium"):
        assert budget.held_seats("acme")["mcp_1"]["state"] == "claimed"
        with pytest.raises(budget.SeatBudgetFull):
            with budget.budget_claim("acme", "mcp_2", role="mcp_server", size_class="small"):
                pass
        # The start reserves the seat's record: the seat is counted once, at the larger of the two.
        registry.reserve("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1")
        assert sum(s["mib"] for s in budget.held_seats("acme").values()) == 3072
    assert registry.store.smembers(budget._claims_key("acme")) == []
    with budget.budget_claim("acme", "mcp_2", role="mcp_server", size_class="small"):
        pass


def test_a_seat_that_always_starts_is_claimed_without_a_check_and_counted(registry: SeatRegistry) -> None:
    DOMAINS["acme"].seat_budget_gib = 1
    _run(registry, "core_1", "worker", "large")
    with budget.budget_claim("acme", "bundle_0", role="bundle", size_class="medium", refuse=False):
        assert budget.held_seats("acme")["bundle_0"]["mib"] == 1024
    assert "bundle_0" not in budget.held_seats("acme")


def test_a_claim_that_fails_its_start_is_dropped(registry: SeatRegistry) -> None:
    with pytest.raises(RuntimeError, match="host down"):
        with budget.budget_claim("acme", "mcp_1", role="mcp_server", size_class="small"):
            raise RuntimeError("host down")
    assert budget.held_seats("acme") == {}


def test_an_expired_claim_is_not_counted(registry: SeatRegistry) -> None:
    registry.store.sadd(budget._claims_key("acme"), "mcp_gone")
    assert budget.held_seats("acme") == {}
    assert registry.store.smembers(budget._claims_key("acme")) == []


def test_a_busy_budget_lock_is_waited_for_then_refused(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget, "_acquire_budget_lock", lambda tid: None)
    monkeypatch.setattr(budget, "LOCK_WAIT_SECONDS", 0.0)
    with pytest.raises(RuntimeError, match="being counted elsewhere"):
        with budget.budget_claim("acme", "mcp_1", role="mcp_server"):
            pass


@pytest.fixture
def installs(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: client)
    from tests.fixtures.bundle_installs import install_bundle

    install_bundle(client, "sales", "1.0.0", tenants=["acme"], hosted=True,
                   catalog={"type": "tools", "namespace": "sales", "resources": {"max_seats": 4}})
    install_bundle(client, "docs", "1.0.0", tenants=["acme"], catalog={"type": "skills"})
    return client


def test_the_seats_that_always_run_are_counted_by_part_and_packages_are_not(registry: SeatRegistry,
                                                                            installs: MemoryRedis) -> None:
    DOMAINS["acme"].desired_workers = 2
    _run(registry, "valkey_1", "valkey", "small")
    # dev-ovh 2026-11-09: counting every installed package's seat put acme's ten packages at 17 GiB of 16.
    assert budget.fixed_seats_mib("acme") == {"worker": 4096, "media": 2048, "device_broker": 1024,
                                              "valkey": 512}
    tools = {"type": "tools", "resources": {"max_seats": 4}}
    assert budget.package_seats_mib(tools, {"size_class": "large", "count": 3}) == 3 * 2048
    assert budget.package_seats_mib(tools, {}) == 1024
    assert budget.package_seats_mib({"type": "skills"}, {"size_class": "large"}) == 0


def test_a_package_whose_own_seats_pass_the_budget_with_the_core_is_refused_and_one_that_lowers_is_not(
    registry: SeatRegistry, installs: MemoryRedis,
) -> None:
    DOMAINS["acme"].seat_budget_gib = 8      # core: 2 + 2 + 1 + 0.25 = 5.25 GiB; sales runs 1 GiB today
    catalog = {"type": "tools", "resources": {"max_seats": 4}}
    problem = budget.fixed_budget_problem("acme", "sales", catalog, {"size_class": "large", "count": 2})
    assert "would hold 9.5 GiB of its 8 GiB seat budget" in problem
    assert budget.fixed_budget_problem("acme", "sales", catalog, {"size_class": "medium", "count": 1}) == ""
    DOMAINS["acme"].seat_budget_gib = 6      # already past: a change that lowers or keeps is not refused
    assert budget.fixed_budget_problem("acme", "sales", catalog, {"size_class": "medium", "count": 1}) == ""
    assert budget.fixed_budget_problem("acme", "docs", {"type": "skills"}, {"size_class": "large"}) == ""
    DOMAINS["acme"].seat_budget_gib = 8      # a new package is held to its own seats, not every package's
    assert budget.fixed_budget_problem("acme", "crm", catalog, {"size_class": "medium", "count": 1}) == ""


def test_the_view_shows_the_budget_and_what_holds_it(registry: SeatRegistry, installs: MemoryRedis) -> None:
    _run(registry, "core_1", "worker", "large")
    _run(registry, "bundle_1", "bundle", "medium", bundle_id="sales")
    view = budget.budget_view("acme")
    assert view["budget_mib"] == 16384 and view["held_mib"] == 3072
    assert view["by_role"] == {"worker": 2048, "bundle": 1024} and view["by_package"] == {"sales": 1024}
    assert [s["seat_id"] for s in view["seats"]] == ["bundle_1", "core_1"]


# --- the ensures that take a claim ----------------------------------------------------------------


class _Backend:
    registry_host_id = "h1"

    def __init__(self) -> None:
        self.started: List[str] = []

    def seat_capabilities(self, seat_id: str) -> frozenset:
        return frozenset()

    def start_seat(self, start: Any) -> Dict[str, Any]:
        self.started.append(start.seat_id)
        return {"success": True, "snapshot_id": "", "link": {"host": "10.0.0.1", "port": 9000}}


def test_an_mcp_server_seat_past_the_budget_is_refused_before_its_start(
    registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.distributed.seats import tenant as seats

    DOMAINS["acme"].seat_budget_gib = 2
    _run(registry, "core_1", "worker", "large")
    backend = _Backend()
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: SimpleNamespace(_backend=backend))
    monkeypatch.setattr("motet.core.mcp.server_control.refuse_disabled", lambda tid, sid: None)
    monkeypatch.setattr(seats, "mcp_server_version", lambda **kw: seats.McpServerVersion("disk", "small", "img"))
    monkeypatch.setattr(seats, "_acquire_one_seat_lock", lambda sid, ttl: Mock())
    monkeypatch.setattr(seats, "start_gated", lambda b, start: b.start_seat(start))
    with pytest.raises(budget.SeatBudgetFull):
        seats.ensure_mcp_server_seat(service_id="playwright", instance_key="k1", tenant_id="acme",
                                     bundle_version="1.0.0")
    assert backend.started == []
    DOMAINS["acme"].seat_budget_gib = 3
    seats.ensure_mcp_server_seat(service_id="playwright", instance_key="k1", tenant_id="acme",
                                 bundle_version="1.0.0")
    assert backend.started == [seats.mcp_server_seat_id("k1", "acme")]


def test_a_workspace_past_the_budget_is_refused_before_its_start(
    registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.distributed.seats import tenant as seats

    DOMAINS["acme"].seat_budget_gib = 2
    _run(registry, "core_1", "worker", "large")
    backend = _Backend()
    monkeypatch.setattr(seats, "start_gated", lambda b, start: b.start_seat(start))
    names = {"seat_id": "workspace_x", "volume_id": "v", "workspace_key": "k"}
    with pytest.raises(budget.SeatBudgetFull, match="a workspace for s needs 512 MiB"):
        seats._ensure_workspace_seat_locked(backend, names, tenant_id="acme",
                                            options={"image_stack": "python", "call_id": "c1", "skill_name": "s"})
    assert backend.started == []

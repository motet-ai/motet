"""
Motet - A package's seat size and count for one organization: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    ``seat_settings`` gives every reader one answer for the class and seat
    count a version runs on for an install: the organization's choice at
    or above the version's ``min_size``, else its type's default raised to
    that minimum; a tools version's count up to its ``max_seats``. Install
    and the settings route refuse a class below the minimum or above the
    plan, and a count above either cap. The plan's caps come from the
    domain record's override, else the tier's setting, else ``large`` and
    four seats.

Dependencies:
    - motet.core.bundles.seat_settings

Usage:
    pytest tests/unit/bundles/test_seat_settings.py -q

Notes:
    - The install path and the old-class discard are covered with the
      deploy and seat tests (``test_deploy_installs``, ``test_mcp_server_version_seats``).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.bundles import seat_settings as ss

pytestmark = pytest.mark.unit

TOOLS = {"type": "tools", "resources": {"min_size": "", "max_seats": 2}}
MCP_LARGE = {"type": "mcp", "resources": {"min_size": "large"}}
SKILLS = {"type": "skills", "resources": {"min_size": "medium"}}
APP = {"type": "app", "resources": {}}


def test_the_class_that_runs_is_the_choice_else_the_types_default_raised_to_the_minimum() -> None:
    assert ss.effective_seat_size(TOOLS) == "medium"
    assert ss.effective_seat_size(TOOLS, {"size_class": "large"}) == "large"
    assert ss.effective_seat_size(MCP_LARGE) == "large"
    assert ss.effective_seat_size(MCP_LARGE, {"size_class": "small"}) == "large"  # below the minimum: the minimum
    assert ss.effective_seat_size(SKILLS, {"size_class": "xlarge"}) == "medium"  # not a skills class
    assert ss.effective_seat_size(APP, {"size_class": "large"}) == ""


def test_a_tools_version_runs_on_its_chosen_count_up_to_its_max_seats() -> None:
    assert ss.effective_seat_count(TOOLS) == 1
    assert ss.effective_seat_count(TOOLS, {"count": 2}) == 2
    assert ss.effective_seat_count(TOOLS, {"count": 5}) == 2
    assert ss.effective_seat_count({"type": "tools", "resources": {}}, {"count": 3}) == 1
    assert ss.effective_seat_count(MCP_LARGE, {"count": 3}) == 0


@pytest.mark.parametrize(("catalog", "size", "count", "found"), [
    (MCP_LARGE, "medium", None, "needs at least 'large'"),
    (TOOLS, "xlarge", None, "above 'large', the largest your plan allows"),
    (SKILLS, "xlarge", None, "a skills bundle runs in small, medium, large"),
    (TOOLS, None, 3, "its publisher allows at most 2 seats"),
    (MCP_LARGE, None, 2, "only a tools bundle takes a seat count"),
    (APP, "large", None, "has no seats to size"),
])
def test_settings_problem_names_why(catalog: dict, size: str, count: int, found: str) -> None:
    assert found in ss.settings_problem(catalog, size, count, ss.PlanCaps())


def test_a_choice_inside_every_cap_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_FC_BUNDLE_CLASSES", "medium,large,xlarge")
    assert ss.settings_problem(TOOLS, "large", 2, ss.PlanCaps()) == ""
    assert ss.settings_problem(TOOLS, "xlarge", 2, ss.PlanCaps(max_size="xlarge")) == ""
    assert "the most your plan allows" in ss.settings_problem(TOOLS, None, 2, ss.PlanCaps(max_seats=1))
    assert ss.settings_problem(APP, None, None, ss.PlanCaps()) == ""


def test_the_plans_caps_come_from_the_domain_then_the_tier_then_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    standard = SimpleNamespace(tier="standard", max_size_class="", max_package_seats=0)
    assert ss.plan_caps("acme", domain=standard) == ss.PlanCaps("large", 4)
    monkeypatch.setenv(ss.ENV_PLAN_MAX_SIZE, "standard=medium,pro=xlarge")
    monkeypatch.setenv(ss.ENV_PLAN_MAX_SEATS, "pro=8")
    assert ss.plan_caps("acme", domain=standard) == ss.PlanCaps("medium", 4)
    pro = SimpleNamespace(tier="pro", max_size_class="", max_package_seats=0)
    assert ss.plan_caps("acme", domain=pro) == ss.PlanCaps("xlarge", 8)
    override = SimpleNamespace(tier="pro", max_size_class="large", max_package_seats=2)
    assert ss.plan_caps("acme", domain=override) == ss.PlanCaps("large", 2)


def test_the_view_lists_the_classes_the_organization_may_choose() -> None:
    view = ss.seats_view(MCP_LARGE, {}, ss.PlanCaps())
    assert view == {"size_class": "large", "chosen_size_class": "", "min_size": "large", "size_classes": ["large"],
                    "plan_max_size_class": "large"}
    tools = ss.seats_view(TOOLS, {"size_class": "large", "count": 2}, ss.PlanCaps(max_seats=4))
    assert tools["size_classes"] == ["medium", "large"] and (tools["count"], tools["max_seats"]) == (2, 2)
    assert ss.seats_view(APP, {}, ss.PlanCaps()) is None


def test_the_domain_record_keeps_the_operators_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, TenantDomainValidationError
    from tests.fixtures.memory_redis import MemoryRedis

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    domains = TenantDomainRegistry(redis_client=MemoryRedis())
    record = domains.upsert_domain(tenant_id="acme", max_size_class="XLarge", max_package_seats=2)
    assert (record.max_size_class, record.max_package_seats) == ("xlarge", 2)
    kept = domains.upsert_domain(tenant_id="acme", tier="pro")  # an upsert that names neither keeps both
    assert (kept.max_size_class, kept.max_package_seats) == ("xlarge", 2)
    assert ss.plan_caps("acme", domain=domains.get_domain("acme")) == ss.PlanCaps("xlarge", 2)
    with pytest.raises(TenantDomainValidationError, match="Must be one of small, medium, large, xlarge"):
        domains.upsert_domain(tenant_id="acme", max_size_class="xsmall")


def test_a_tools_bundle_runs_in_the_classes_the_stack_offers_bundle_seats(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.roles import bundle_process_memory_mib

    assert ss.runnable_classes("tools") == ("medium", "large")
    big = ss.PlanCaps(max_size="xlarge")
    assert "this stack runs tools bundles in medium, large" in ss.settings_problem(TOOLS, "xlarge", None, big)
    monkeypatch.setenv("MOTET_FC_BUNDLE_CLASSES", "medium,large,xlarge")
    assert ss.settings_problem(TOOLS, "xlarge", None, big) == ""
    assert ss.seats_view(TOOLS, {}, big)["size_classes"] == ["medium", "large", "xlarge"]
    assert ss.runnable_classes("mcp") == ("small", "medium", "large")  # MCP servers keep their own goldens
    assert [bundle_process_memory_mib(c) for c in ("medium", "large", "xlarge", "")] == [512, 1536, 2560, 512]


def test_the_seats_route_reads_the_named_organization_awake(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ovh 2026-11-08: a platform admin's read for another organization whose Valkey slept answered ASLEEP."""
    from types import SimpleNamespace

    from motet.core.distributed.tenant_valkey_sleep import waking_scope
    from motet.interfaces.api.v1 import deploy as deploy_api

    seen = []

    def _installed(_redis, tenant, bundle_id):
        seen.append(set(waking_scope()))
        return SimpleNamespace(seats={}), dict(MCP_LARGE)

    monkeypatch.setattr(ss, "installed_catalog", _installed)
    monkeypatch.setattr(ss, "plan_caps", lambda tenant, domain=None: ss.PlanCaps())
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: None)
    view = deploy_api._bundle_seats_view("globex", "playwright")
    assert seen == [{"globex"}] and view["tenant_id"] == "globex" and view["size_class"] == "large"


def test_a_package_needs_a_larger_class_when_it_ran_out_of_memory_or_came_near_its_limit() -> None:
    # A bundle seat's code may use its class less the runtime's 512 MiB.
    assert ss.size_suggestion("bundle", "medium", 470, 0) == {
        "reason": "near_limit", "raise_to": "large", "percent": 92, "oom_kills": 0, "size_class": "medium"}
    assert ss.size_suggestion("bundle", "medium", 400, 0) is None
    assert ss.size_suggestion("mcp_server", "small", 470, 0)["percent"] == 92
    assert ss.size_suggestion("workspace", "small", None, 2)["reason"] == "out_of_memory"
    assert ss.size_suggestion("bundle", "xlarge", None, 1)["raise_to"] == ""
    assert ss.size_suggestion("bundle", "", 900, 3) is None


def test_compute_times_package_rows_say_their_peak_against_their_limit() -> None:
    from motet.interfaces.api.v1.cost import _with_suggestion

    row = _with_suggestion({"role": "bundle", "size_class": "large", "peak_mib": 768, "oom_kills": 0})
    assert row["peak_percent"] == 50 and row["suggestion"] is None
    assert _with_suggestion({"role": "mcp_server", "size_class": "small", "peak_mib": None, "oom_kills": 0})["peak_percent"] is None

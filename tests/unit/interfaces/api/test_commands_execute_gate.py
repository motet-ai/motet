"""
Motet - Execute route gate tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-18

Description:
    ``POST /api/v1/commands/{type}/execute`` runs a command as its caller,
    so a member reaches only the member commands: a platform command
    (``core.worker_lifecycle``, the seat commands, tenants, schedules,
    deployment) and the runtime's own steps are 403 for anyone but a
    platform admin, and a core command no group names is refused too. Every
    registered core command is in exactly one group, and discovery reports
    each one's ``api_access``.

Dependencies:
    - motet.core.commands.api_exposure: the groups
    - motet.interfaces.api.v1.commands: the router, on a bare FastAPI app
    - global_invoker.execute_command, patched to record what was dispatched

Usage:
    pytest tests/unit/interfaces/api/test_commands_execute_gate.py -q

Notes:
    - The command registry is the real one (core commands registered in-process).
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.commands import api_exposure as exposure
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
MEMBER = Principal(id="acme-user", roles=["user"], tenant_id="acme")
TENANT_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")


def _defined_in_motet(registration: Any) -> bool:
    """A command Motet ships (not one a test registered under ``core.``)."""
    impl = registration.implementation
    func = getattr(impl, "_original_function", None) or impl
    return str(getattr(func, "__module__", "")).startswith("motet.")


def _registered_core_commands() -> List[str]:
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()
    return sorted(n for n, reg in command_type_registry.get_all_registrations().items()
                  if str(n).startswith("core.") and _defined_in_motet(reg))


def test_every_core_command_is_in_exactly_one_group() -> None:
    groups = (exposure.MEMBER_COMMANDS, exposure.PLATFORM_ONLY_COMMANDS, exposure.RUNTIME_COMMANDS)
    unclassified = [n for n in _registered_core_commands() if sum(n in g for g in groups) != 1]
    assert unclassified == [], f"classify these in motet/core/commands/api_exposure.py: {unclassified}"
    registered = set(_registered_core_commands())
    stale = sorted(n for g in groups for n in g if n not in registered)
    assert stale == [], f"no longer registered: {stale}"


@pytest.mark.parametrize("command_type, platform_admin, refused", [
    ("core.model_stream", False, False),
    ("core.worker_lifecycle", False, True),
    ("core.ensure_tenant_seat", False, True),
    ("core.claim_tenant_worker", False, True),
    ("core.resume_agent_turn", False, True),
    ("core.something_new", False, True),          # not classified: closed
    ("core.worker_lifecycle", True, False),       # a platform admin runs anything
    ("shop.table_tool", False, False),            # a bundle's command: its targeting decides
])
def test_who_may_run_what(command_type: str, platform_admin: bool, refused: bool) -> None:
    assert bool(exposure.execute_refusal(command_type, platform_admin=platform_admin)) is refused


@pytest.fixture()
def dispatched(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    _registered_core_commands()  # the API process registers them at start
    sent: List[Any] = []

    def _execute(command: Any, *_a: Any, **_k: Any) -> Dict[str, Any]:
        sent.append(command)
        return {"status": "success", "data": {"ok": True}}

    monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", _execute)
    return sent


def _client(principal: Principal) -> TestClient:
    from motet.interfaces.api.v1.commands import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.mark.parametrize("principal", [MEMBER, TENANT_ADMIN])
def test_a_member_or_tenant_admin_cannot_run_lifecycle_or_seat_commands(principal: Principal, dispatched: List[Any]) -> None:
    client = _client(principal)
    for command_type, data in (
        ("core.worker_lifecycle", {"worker_id": "core_w1", "action": "stop"}),
        ("core.ensure_tenant_seat", {"tenant_id": "acme"}),
        ("core.release_tenant_seats", {"tenant_id": "acme"}),
    ):
        response = client.post(f"/api/v1/commands/{command_type}/execute", json={"data": data})
        assert response.status_code == 403, (command_type, response.text)
    assert dispatched == []


def test_a_member_runs_a_member_command_and_a_platform_admin_a_platform_one(dispatched: List[Any]) -> None:
    response = _client(MEMBER).post("/api/v1/commands/core.model_list/execute", json={"data": {}})
    assert response.status_code == 200, response.text
    response = _client(ADMIN).post("/api/v1/commands/core.tenant_domain_list/execute", json={"data": {}})
    assert response.status_code == 200, response.text
    assert [c.get_command_type() for c in dispatched] == ["core.model_list", "core.tenant_domain_list"]


def test_discovery_reports_api_access() -> None:
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.interfaces.api.v1.commands import _registration_to_dict

    _registered_core_commands()
    assert _registration_to_dict(command_type_registry.get("core.model_stream"))["api_access"] == "member"
    assert _registration_to_dict(command_type_registry.get("core.release_tenant_seats"))["api_access"] == "platform"
    assert _registration_to_dict(command_type_registry.get("core.finalize_turn"))["api_access"] == "runtime"

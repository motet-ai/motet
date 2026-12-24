"""
Motet - Execute route gate tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    ``POST /api/v1/commands/{type}/execute`` runs a command as its caller,
    so a member reaches only the commands open to members; any other is 403
    for anyone but a platform admin. Discovery reports each command's
    ``open_to``. The marks are held in tests/unit/core/commands/test_open_to.py.

Dependencies:
    - motet.core.commands.open_to: the marks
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

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
MEMBER = Principal(id="acme-user", roles=["user"], tenant_id="acme")
TENANT_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")


def _register_core_commands() -> None:
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()


@pytest.fixture()
def dispatched(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    _register_core_commands()  # the API process registers them at start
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


def test_discovery_reports_where_a_command_may_be_named() -> None:
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.interfaces.api.v1.commands import _registration_to_dict

    _register_core_commands()
    for command_type, open_to in (("core.model_stream", "members"), ("core.finalize_turn", "authors"),
                                  ("core.release_tenant_seats", "internal")):
        assert _registration_to_dict(command_type_registry.get(command_type))["open_to"] == open_to

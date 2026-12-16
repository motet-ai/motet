"""
Motet - X-Role Cannot Add Roles Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The ``X-Role`` header is client-supplied. Chat, agent listing and tool
    execution used to append it to the authenticated principal's roles, so
    a regular user sending ``X-Role: admin`` reached admin tools and
    admin-only agents. A request now carries only the principal's own
    roles; ``X-Role`` can select a role the principal holds and is ignored
    otherwise.

Dependencies:
    - motet.interfaces.api.shared.auth: verified_principal_roles, held_role
    - motet.interfaces.api.v1.agents: the list route on a bare FastAPI app

Usage:
    pytest tests/unit/interfaces/api/test_x_role_cannot_add_roles.py -q

Notes:
    - The agent list dispatch is patched to capture the command's data.
"""

from __future__ import annotations

from typing import Any, List
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal, held_role, verified_principal_roles

USER = Principal(id="acme-user", roles=["user", "user"], tenant_id="acme", project_id="default")


def test_a_requested_role_the_principal_lacks_is_ignored() -> None:
    assert verified_principal_roles(USER, "admin") == ["user"]
    assert verified_principal_roles(USER, "user") == ["user"]
    assert verified_principal_roles(USER) == ["user"]
    assert held_role(USER, "admin") is None and held_role(USER, " user ") == "user" and held_role(USER, None) is None


def test_agent_listing_does_not_take_admin_from_the_header() -> None:
    import motet.interfaces.api.v1.agents as agents_module

    app = FastAPI()
    app.include_router(agents_module.router)
    app.dependency_overrides[get_current_principal] = lambda: USER
    seen: List[Any] = []

    def _execute(command: Any) -> dict:
        seen.append(command.data)
        return {"status": "completed", "result": {"status": "success", "data": {"agents": []}}}

    path = next(r.path for r in agents_module.router.routes
                if "GET" in (getattr(r, "methods", None) or ()) and r.path.rstrip("/").endswith("agents"))
    with patch("motet.core.workers.global_invoker.execute_command", side_effect=_execute):
        TestClient(app).get(path, headers={"X-Role": "admin"})
    assert seen and list(seen[0].principal_roles) == ["user"]

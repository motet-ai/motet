"""
Motet - Seat lease roles at the API: a lease for the Valkey gateway alone is not an API credential

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-14

Description:
    An MCP server seat that serves its own stream link holds a lease so the
    Valkey gateway knows it. That lease must open nothing at the API: no
    vault read, no artifact credentials, no lockbox route.

Dependencies:
    - pytest; fastapi
    - motet.interfaces.api.shared.auth: principal_from_seat_lease

Usage:
    pytest tests/unit/interfaces/api/test_seat_lease_roles.py -q

Notes:
    - The seat registry is replaced by a stand-in that verifies one token
      as the session under test.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from motet.core.distributed.seats.registry import SeatLeaseSession
from motet.interfaces.api.shared.auth import principal_from_seat_lease


def _registry(monkeypatch: pytest.MonkeyPatch, session: SeatLeaseSession) -> None:
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SimpleNamespace(verify_lease=lambda token: session))


def test_a_worker_seats_lease_is_a_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, SeatLeaseSession(seat_id="core_ab12cd34", role="worker", tenant_id="acme", host_id="h1"))

    principal = principal_from_seat_lease("sl_token")

    assert principal is not None and principal.tenant_id == "acme" and principal.claims["seat_role"] == "worker"


@pytest.mark.parametrize("role", ["mcp_server", "workspace"])
def test_a_lease_of_a_role_without_vault_access_is_refused(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    _registry(monkeypatch, SeatLeaseSession(seat_id="mcp_0a1b2c3d4e", role=role, tenant_id="acme", host_id="h1"))

    with pytest.raises(HTTPException) as refused:
        principal_from_seat_lease("sl_token")

    assert refused.value.status_code == 401 and "not accepted by the API" in refused.value.detail
